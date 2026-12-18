"""Client for the hotel system's API.

The system is old and slow, so every call goes through:
  * a rate limiter (we stay under 5 requests a second),
  * retries with growing pauses for timeouts, 429 and 5xx answers,
  * tolerant JSON parsing (lists may come bare or wrapped in an object).
"""
import json
import random
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from typing import Any, Optional


class APIError(Exception):
    def __init__(self, status: int, payload: Any):
        self.status = status
        self.payload = payload
        super().__init__(f"HTTP {status}: {str(payload)[:300]}")

    @property
    def text(self) -> str:
        return json.dumps(self.payload) if not isinstance(self.payload, str) else self.payload


class RateLimiter:
    """Spaces requests evenly: at most `rps` per second across all threads."""

    def __init__(self, rps: float):
        self.interval = 1.0 / max(rps, 0.1)
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            if self.next_at > now:
                time.sleep(self.next_at - now)
                now = self.next_at
            self.next_at = now + self.interval

    def pause(self, seconds: float) -> None:
        """Back off everybody, e.g. after a 429."""
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic() + seconds)


def _try_json(raw: str) -> Any:
    try:
        return json.loads(raw) if raw.strip() else {}
    except ValueError:
        return raw


def extract_list(payload: Any, *keys: str) -> list:
    """Find the list inside an answer, whatever it is wrapped in."""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for k in keys + ("data", "items", "results"):
        v = payload.get(k)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            inner = extract_list(v, *keys)
            if inner:
                return inner
    # Fall back to the first list value in the object.
    for v in payload.values():
        if isinstance(v, list) and (not v or isinstance(v[0], dict)):
            return v
    return []


# ----------------------------------------------------------------- paging
# The booking list can come in pages. We don't rely on one format: we read
# whatever paging fields the answer has, wherever they sit.
_HINT_KEYS = {"next", "next_url", "next_page", "next_page_url", "next_link", "next_cursor", "cursor",
              "next_page_token", "page_token", "continuation", "has_more", "more", "has_next", "has_next_page",
              "page", "current_page", "page_number", "pages", "total_pages", "page_count", "last_page",
              "total", "total_count", "total_items", "count", "per_page", "page_size", "limit", "offset"}
_HINT_HOLDERS = ("meta", "pagination", "paging", "page_info", "pageinfo", "links", "_links", "info")


def paging_hints(payload: Any) -> dict:
    """Paging fields of an answer (top level, or inside meta / pagination / links)."""
    out: dict = {}
    if not isinstance(payload, dict):
        return out
    sources = [payload] + [payload[k] for k in _HINT_HOLDERS if isinstance(payload.get(k), dict)]
    for src in sources:
        for k, v in src.items():
            lk = str(k).lower()
            if lk not in _HINT_KEYS or lk in out or isinstance(v, list):
                continue
            if isinstance(v, dict):  # e.g. links.next = {"href": "..."}
                v = v.get("href") or v.get("url")
            out[lk] = v
    return out


def _int(v: Any) -> Optional[int]:
    if isinstance(v, bool):
        return None
    try:
        return int(str(v))
    except (TypeError, ValueError):
        return None


def link_to_path(link: str, base_url: str, resource: str = "/bookings") -> str:
    """Turn a 'next' link (full URL, absolute path or '?query') into a path below the API base."""
    if link.startswith("?"):
        return resource + link
    if link.startswith(("http://", "https://")):
        if link.startswith(base_url):
            return link[len(base_url):] or resource
        u = urllib.parse.urlparse(link)
        link = u.path + (("?" + u.query) if u.query else "")
    base_path = urllib.parse.urlparse(base_url).path.rstrip("/")
    if base_path and link.startswith(base_path):
        link = link[len(base_path):]
    return link if link.startswith("/") else "/" + link


def next_page_requests(payload: Any, base_url: str, page_no: int, collected: int, page_len: int,
                       last_id: Any, resource: str = "/bookings", last_page_param: Optional[int] = None) -> list:
    """Ways to ask for the page after `page_no`, best first: (style, path, hinted).

    hinted=True when the answer itself says there is more; False for guesses
    that are only worth trying when the answer has no paging fields at all.
    last_page_param: the ?page= value of the page just read, when known (None
    for the first page while we don't know if pages count from 0 or 1)."""
    h = paging_hints(payload)
    q = urllib.parse.quote
    out: list = []

    def add(style: str, path: str, hinted: bool) -> None:
        if path and all(p != path for _, p, _ in out):
            out.append((style, path, hinted))

    # The answer says plainly that this is the last page.
    page = _int(h.get("page", h.get("current_page", h.get("page_number"))))
    pages = _int(h.get("total_pages", h.get("pages", h.get("page_count", h.get("last_page")))))
    total = _int(h.get("total", h.get("total_count", h.get("total_items"))))
    more_flag = next((h[k] for k in ("has_more", "has_next", "has_next_page", "more") if k in h), None)
    end = (more_flag is False or (page is not None and pages is not None and page >= pages)
           or (total is not None and collected >= total)
           or ("next" in h and h["next"] in (None, "", False) and more_flag is not True))
    if end:
        return out
    for k in ("next_url", "next_page_url", "next_link", "next"):
        v = h.get(k)
        if isinstance(v, str) and v.startswith(("http://", "https://", "/", "?")):
            add("link", link_to_path(v, base_url, resource), True)
    size = _int(h.get("per_page", h.get("page_size", h.get("limit")))) or page_len
    for k in ("next_cursor", "next_page_token", "continuation", "cursor", "next", "next_page"):
        v = h.get(k)
        if v is None or isinstance(v, bool) or (isinstance(v, str) and (not v or v.startswith(("http", "/", "?")))):
            continue
        sv = q(str(v), safe="")
        if k == "next_page" or (k == "next" and _int(v) is not None and page is not None):
            add("page", f"{resource}?page={sv}", True)
        elif k in ("next_page_token", "page_token"):
            add("page_token", f"{resource}?page_token={sv}", True)
        else:
            add("cursor", f"{resource}?cursor={sv}", True)
            add("after", f"{resource}?after={sv}", True)
            if _int(v) is not None:
                add("page", f"{resource}?page={sv}", True)
    hinted_more = bool(more_flag) or (pages is not None and page is not None and page < pages) or \
        (total is not None and collected < total)
    if "offset" in h and _int(h.get("offset")) is not None:
        add("offset", f"{resource}?offset={_int(h['offset']) + page_len}&limit={size}", hinted_more)
    if page is not None:
        add("page", f"{resource}?page={page + 1}", hinted_more)
    # No (usable) paging fields: guesses, tried once and remembered if one works.
    if last_page_param is not None:
        add("page", f"{resource}?page={last_page_param + 1}", hinted_more)
    elif page_no == 1:
        # ?page=1 first: if pages count from 1 it repeats what we have (no new
        # bookings, so it is skipped); if they count from 0 it is the second page.
        add("page", f"{resource}?page=1", hinted_more)
        add("page", f"{resource}?page=2", hinted_more)
    else:
        add("page", f"{resource}?page={page_no + 1}", hinted_more)
    add("offset", f"{resource}?offset={collected}", hinted_more)
    if last_id is not None:
        sid = q(str(last_id), safe="")
        add("after", f"{resource}?after={sid}", hinted_more)
        add("cursor", f"{resource}?cursor={sid}", hinted_more)
    if page_no == 1:
        add("big", f"{resource}?limit=1000", hinted_more)
        add("big", f"{resource}?per_page=1000", hinted_more)
        add("big", f"{resource}?page_size=1000", hinted_more)
    return out


class HotelAPI:
    def __init__(self, base_url: str, key: str, rps: float = 4, timeout: float = 10, log=print):
        self.base_url = base_url.rstrip("/")
        self.key = key
        self.timeout = timeout
        self.limiter = RateLimiter(rps)
        self.log = log
        self.hotel_time: Optional[str] = None
        self.stats: Counter = Counter()

    # ------------------------------------------------------------------ core
    def _note_time(self, payload: Any) -> None:
        if isinstance(payload, dict):
            ht = payload.get("hotel_time")
            if ht is None and isinstance(payload.get("data"), dict):
                ht = payload["data"].get("hotel_time")
            if ht is not None:
                self.hotel_time = str(ht)

    def request(self, method: str, path: str, body: Optional[dict] = None, retries: int = 4) -> Any:
        url = self.base_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Accept": "application/json",
            "User-Agent": "hotel-agent/1.0 (+python)",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        attempt = 0
        while True:
            attempt += 1
            self.limiter.wait()
            self.stats[f"{method} {path.split('?')[0]}"] += 1
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                payload = _try_json(raw)
                if isinstance(payload, str) and method == "GET":
                    # Garbled answer from the old system: try again.
                    raise ValueError("answer was not JSON")
                self._note_time(payload)
                if method == "POST" and isinstance(payload, dict) and (
                        payload.get("ok") is False or payload.get("success") is False or payload.get("error")):
                    raise APIError(422, payload)  # "200 OK" that is really a refusal
                return payload
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", "replace")
                payload = _try_json(raw)
                self._note_time(payload)
                status = e.code
                if status == 429 or status >= 500:
                    self.stats[f"http_{status}"] += 1
                    if attempt <= retries:
                        retry_after = e.headers.get("Retry-After") if e.headers else None
                        try:
                            delay = float(retry_after) if retry_after else 0.0
                        except ValueError:
                            delay = 0.0
                        delay = delay or min(6.0, 0.4 * (2 ** (attempt - 1))) + random.random() * 0.3
                        if status == 429:
                            self.limiter.pause(delay)
                        time.sleep(delay)
                        continue
                raise APIError(status, payload)
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ValueError) as e:
                self.stats["network_error"] += 1
                if attempt <= retries:
                    time.sleep(min(6.0, 0.4 * (2 ** (attempt - 1))) + random.random() * 0.3)
                    continue
                raise APIError(0, f"{type(e).__name__}: {e}")

    # ------------------------------------------------------------- endpoints
    def status(self) -> Any:
        return self.request("GET", "/status")

    def rooms(self) -> list:
        return extract_list(self.request("GET", "/rooms"), "rooms")

    def bookings(self) -> list:
        return extract_list(self.request("GET", "/bookings"), "bookings")

    def bookings_page(self, query: str = "") -> Any:
        """One raw page of the booking list (the list can come in pages)."""
        return self.request("GET", "/bookings" + query, retries=2)

    def get_path(self, path: str) -> Any:
        """GET any path below the API base, e.g. a 'next page' link."""
        return self.request("GET", path, retries=2)

    def booking(self, booking_id: Any) -> Any:
        return self.request("GET", f"/bookings/{urllib.parse.quote(str(booking_id), safe='')}", retries=1)

    def events(self, after: Any) -> Any:
        return self.request("GET", f"/events?after={after}")

    def assign(self, booking_id: Any, room: Any) -> Any:
        return self.request("POST", "/assign", {"booking_id": booking_id, "room": room}, retries=3)

    def clean(self, room: Any) -> Any:
        return self.request("POST", "/clean", {"room": room}, retries=2)

    def repair(self, room: Any) -> Any:
        return self.request("POST", "/repair", {"room": room}, retries=2)

    def reply(self, message_id: Any, text: str, topics: list, escalate: bool) -> Any:
        body = {"message_id": message_id, "text": text, "topics": topics, "escalate": bool(escalate)}
        return self.request("POST", "/reply", body, retries=3)
