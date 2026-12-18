"""The hotel manager: one loop that reads what happened and fixes the hotel.

Every second it:
  1. reads new events (arrivals, check-outs, messages, the notice ...),
  2. refreshes the room list (who is where, what is clean),
  3. answers messages, plans rooms, moves guests only when it must,
     sends cleaners and the repair person,
  4. reads commands you type with hotelctl.py.

It works like a thermostat: it compares how the hotel *should* be with how
it *is* and makes the smallest change that closes the gap. If a call fails
it simply tries again on the next round.
"""
import json
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional

from .api import APIError, extract_list, next_page_requests, paging_hints
from .brain import Brain, safe_reply, template_reply
from .model import (DAY_END, Booking, Room, as_bool, fmt, key_of, merge_constraints, parse_date,
                    parse_time, rank)
from .planner import Planner
from .state import State

UNKNOWN_HOLD_MIN = 3   # hotel minutes a guest we only know by number may wait for their booking lookup
REJECT_AFTER_MIN = 4   # hotel minutes after which a ready room the guest is not in counts as refused
REJECT_AFTER_S = 2.0   # ... and at least this many real seconds (two looks at the room list)
GIVE_UP_MIN = 31       # a guest without a room leaves after 30 hotel minutes (hotel rule)

BUSY_WORDS = ("busy", "no cleaner", "not available", "unavailable", "already", "all cleaners", "occupied",
              "in progress", "no free")


def is_finished(p) -> bool:
    if not isinstance(p, dict):
        return False
    for k in ("finished", "day_finished", "is_finished", "done", "over", "ended", "complete", "completed"):
        if k in p and as_bool(p[k]):
            return True
    s = str(p.get("status", p.get("state", p.get("day_status", "")))).lower()
    return s in ("finished", "ended", "over", "complete", "completed", "closed", "done")


def is_running(p) -> bool:
    if not isinstance(p, dict) or is_finished(p):
        return False
    s = str(p.get("status", p.get("state", p.get("day_status", "")))).lower()
    if s in ("running", "active", "started", "in_progress", "open", "live", "ongoing"):
        return True
    if s in ("not_started", "waiting", "idle", "pending", "none", "no_day", "ready", "not started"):
        return False
    for k in ("running", "active", "started", "in_progress"):
        if k in p:
            return as_bool(p[k])
    if "finished" in p or "hotel_time" in p:
        return True   # unknown format: better to start than to wait forever
    return False


class Agent:
    def __init__(self, cfg, api, brain: Brain, log, fresh: bool = False, dry_run: bool = False):
        self.cfg = cfg
        self.api = api
        self.brain = brain
        self.llm = brain.llm
        self.log = log
        self.fresh = fresh
        self.dry_run = dry_run
        self.state = State(cfg.state_file)
        self.rooms: Dict[str, Room] = {}
        self.bookings: Dict[str, Booking] = {}
        self.events_after = 0
        self.seen_events = set()
        self.now: Optional[int] = None
        self.hotel_date = None
        self.finished = False
        self.replaying = False
        self.movers: Dict[str, str] = {}
        self.planned_for: Dict[str, Booking] = {}
        self.clean_sent: Dict[str, float] = {}
        self.clean_cooldown: Dict[str, float] = {}
        self.cleaner_block_until = 0.0
        self.priority_clean = set()
        self.repair_queue: List[dict] = []
        self.repair_active: Optional[dict] = None
        self.repair_block_until = 0.0
        self.messages: Dict[str, dict] = {}
        self.pending_notices: List[dict] = []
        self.comment_jobs: Dict[str, tuple] = {}
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.planner = Planner(self)
        self.count = Counter()
        self.last = Counter()       # monotonic time of last run per job
        self.rooms_due = True
        self.wait_warned: Dict[str, float] = {}
        self.page_style: Optional[str] = None   # how the booking list pages ("page", "offset", ... or "none")
        self.first_page_param: Optional[int] = None  # ?page= value of the first page (0 or 1), once known
        self.bookings_shape_logged = False
        self.bookings_count_logged = 0
        self.lookup_failures = 0                # GET /bookings/<id> refused in a row

    # ================================================================ helpers
    @property
    def closures(self) -> dict:
        return self.state["closures"]

    @property
    def pinned(self) -> dict:
        return self.state["pinned"]

    @property
    def cleaners_total(self) -> int:
        v = self.state["cleaners_total"]
        return self.cfg.cleaners if v is None else int(v)

    @property
    def paused(self) -> bool:
        return bool(self.state["paused"])

    def update_time(self) -> None:
        ht = self.api.hotel_time
        if ht is None:
            return
        if self.hotel_date is None:
            self.hotel_date = parse_date(ht)
        t = parse_time(ht, self.hotel_date)
        if t is not None and (self.now is None or t >= self.now or t < self.now - 600):
            self.now = t
            self.state.data["last_hotel_min"] = t

    def call(self, fn, *args):
        """Run an API call, keep hotel time fresh. Raises APIError."""
        try:
            return fn(*args)
        finally:
            self.update_time()

    def is_closed(self, room_key: str) -> bool:
        c = self.closures.get(room_key)
        if not c:
            return False
        until = c.get("until")
        return not (until is not None and self.now is not None and self.now >= until)

    def booking_by_occupant(self, occ: Optional[str]) -> Optional[Booking]:
        if occ is None:
            return None
        if occ in self.bookings:
            return self.bookings[occ]
        low = occ.strip().lower()
        for b in self.bookings.values():
            if b.guest and b.guest.strip().lower() == low:
                return b
        return None

    def find_booking(self, ref: Optional[str]) -> Optional[Booking]:
        if not ref:
            return None
        if ref in self.bookings:
            return self.bookings[ref]
        low = ref.lower()
        for b in self.bookings.values():
            if b.guest and (low in b.guest.lower() or b.guest.lower() in low):
                return b
        return None

    def room_of_guest(self, bid: Optional[str], b: Optional[Booking] = None) -> Optional[str]:
        """The room the room list shows this booking (or guest name) in, even if we know nothing else."""
        names = {x.strip().lower() for x in (bid or "", b.guest if b else "") if x and x.strip()}
        for r in self.rooms.values():
            if r.occupied_by and r.occupied_by.strip().lower() in names:
                return r.key
        return None

    def get_booking(self, raw_id) -> Booking:
        key = str(raw_id)
        b = self.bookings.get(key)
        if b is None:
            b = Booking(raw_id)
            self.bookings[key] = b
            if key in self.state["overrides"]:
                b.override = dict(self.state["overrides"][key])
            if key in self.state["message_constraints"]:
                b.message_constraints = self.state["message_constraints"][key]
            if key in self.state["posted"]:
                b.posted_room = self.state["posted"][key]
        return b

    def free_for(self, room: Room, b: Booking) -> bool:
        """Free, or only 'occupied' by b's own reservation."""
        if room.occupied_by is None:
            return True
        occ = self.booking_by_occupant(room.occupied_by)
        return occ is not None and occ.id == b.id and b.in_room is None

    def ready_for(self, room: Room, b: Booking) -> bool:
        return self.free_for(room, b) and room.clean and not room.cleaner_inside

    def posted_owner(self, room_key: str, exclude: str) -> Optional[Booking]:
        for b in self.bookings.values():
            if b.id != exclude and b.active and b.in_room is None and b.posted_room == room_key:
                return b
        return None

    def banner(self, title: str, lines: List[str]) -> None:
        bar = "!" * 72
        self.log(bar, "alert")
        self.log(f"!!  {title}", "alert")
        for ln in lines:
            self.log(f"!!  {ln}", "alert")
        self.log(bar, "alert")
        print("\a", end="", flush=True)

    # ================================================================ startup
    def wait_for_day(self) -> None:
        shown = 0.0
        while True:
            try:
                p = self.call(self.api.status)
                if is_running(p):
                    self.log(f"Day is running. Hotel time {fmt(self.now)}.", "info")
                    return
                if is_finished(p):
                    msg = "The last day has finished. Start a new day on the task page; I'll begin automatically."
                else:
                    msg = f"Waiting for the day to start (status: {json.dumps(p)[:120]})"
            except APIError as e:
                if e.status in (401, 403):
                    raise SystemExit(f"The hotel API refused the key: {e}. Check HOTEL_API_KEY in your .env file.")
                msg = f"Waiting for the day to start ({e})"
            if time.monotonic() - shown > 10:
                self.log(msg, "info")
                shown = time.monotonic()
            time.sleep(2)

    def start(self) -> None:
        self.wait_for_day()
        first = self.call(self.api.events, 0)
        evs = extract_list(first, "events")
        fp = self.fingerprint(evs[0]) if evs else None
        reasons = []
        if self.fresh:
            reasons.append("--fresh given")
        if self.state.age_seconds() > 45 * 60:
            reasons.append("memory file is old")
        if fp and self.state["fingerprint"] and fp != self.state["fingerprint"]:
            reasons.append("this is a different day")
        last = self.state["last_hotel_min"]
        if last is not None and self.now is not None and self.now < last - 20:
            reasons.append("hotel clock went backwards (new day)")
        if reasons:
            offset = os.path.getsize(self.cfg.commands_file) if os.path.exists(self.cfg.commands_file) else 0
            self.state.reset(keep_commands_offset=offset)
            self.log(f"Starting with a fresh memory ({', '.join(reasons)}).", "info")
        else:
            self.log("Resuming the day from state.json (replies already sent will not be repeated).", "info")
        if fp:
            self.state["fingerprint"] = fp
        self.state.data["last_hotel_min"] = self.now

        self.refresh_rooms(force=True)
        self.load_bookings(initial=True)
        self.replaying = True
        self.process_events_page(first)
        self.poll_events(max_pages=400)
        self.replaying = False
        for bid, room in self.state["posted"].items():
            if bid in self.bookings:
                self.bookings[bid].posted_room = room
        self.refresh_rooms(force=True)
        self.log(f"Loaded {len(self.rooms)} rooms, {len(self.bookings)} bookings, "
                 f"{len(self.seen_events)} past events. AI: {self.llm.describe()}.", "info")
        if self.closures:
            self.log(f"Closed rooms remembered: {', '.join(sorted(self.closures))}", "warn")
        self.state.save(force=True)

    @staticmethod
    def fingerprint(ev: dict) -> str:
        return f"{ev.get('event_id', ev.get('id'))}|{ev.get('type')}|{ev.get('occurred_at')}"

    # ================================================================== loop
    def run(self) -> None:
        self.start()
        while not self.finished:
            t0 = time.monotonic()
            for job in (self.check_status, self.poll_events, self.refresh_rooms, self.refresh_bookings,
                        self.fill_unknown_bookings, self.read_commands, self.collect_comment_ai, self.handle_notices,
                        self.handle_messages, self.compute_movers, self.plan_and_assign,
                        self.handle_cleaning, self.handle_repairs, self.print_status):
                try:
                    job()
                except APIError as e:
                    self.log(f"{job.__name__}: API problem, will retry: {e}", "warn")
                except Exception as e:  # never let one bug stop the hotel
                    self.count["internal_errors"] += 1
                    self.log(f"{job.__name__}: internal error {type(e).__name__}: {e}", "warn")
                if self.finished:
                    break
            self.state.save()
            time.sleep(max(0.05, 1.0 - (time.monotonic() - t0)))
        self.finish()

    def finish(self) -> None:
        self.state.save(force=True)
        self.log("=" * 72, "info")
        self.log("The day is over. Check your score on the task page.", "action")
        c = self.count
        self.log(f"Rooms given: {c['assigned']} | moves: {c['moves']} | cleans: {c['cleans']} | "
                 f"repairs: {c['repairs']} | replies: {c['replies']} (escalated {c['escalated']})", "info")
        calls = sum(v for k, v in self.api.stats.items() if k.startswith(("GET", "POST")))
        errs = {k: v for k, v in self.api.stats.items() if not k.startswith(("GET", "POST"))}
        self.log(f"API calls: {calls}, problems: {errs or 'none'} | AI calls: {self.llm.calls} "
                 f"(failed {self.llm.failures})", "info")
        self.pool.shutdown(wait=False)

    def check_status(self) -> None:
        if time.monotonic() - self.last["status"] < 5:
            return
        self.last["status"] = time.monotonic()
        try:
            p = self.call(self.api.status)
        except APIError as e:
            if e.status in (404, 409, 410) and (self.now or 0) >= DAY_END - 5:
                self.finished = True
                return
            raise
        if is_finished(p) or (not is_running(p) and (self.now or 0) >= DAY_END - 5):
            self.finished = True

    # ================================================================ events
    def poll_events(self, max_pages: int = 6) -> None:
        for _ in range(max_pages):
            payload = self.call(self.api.events, self.events_after)
            n = self.process_events_page(payload)
            if n < 50:
                break

    def process_events_page(self, payload) -> int:
        evs = extract_list(payload, "events")
        nxt = payload.get("next") if isinstance(payload, dict) else None
        if nxt is None and isinstance(payload, dict):
            nxt = payload.get("next_after", payload.get("cursor"))
        for ev in evs:
            if isinstance(ev, dict):
                if self.state["fingerprint"] is None:
                    self.state["fingerprint"] = self.fingerprint(ev)
                self.handle_event(ev)
        if nxt is not None:
            self.events_after = nxt
        elif evs:
            last = evs[-1]
            self.events_after = last.get("event_id", last.get("id", self.events_after))
        return len(evs)

    def handle_event(self, ev: dict) -> None:
        eid = str(ev.get("event_id", ev.get("id")))
        if eid in self.seen_events:
            return
        self.seen_events.add(eid)
        et = str(ev.get("type", "")).lower()
        data = ev.get("data") or {}
        if not isinstance(data, dict):
            data = {"value": data}
        at = parse_time(ev.get("occurred_at"), self.hotel_date)
        if at is not None and not self.replaying and (self.now is None or at > self.now):
            self.now = at
        quiet = self.replaying
        bid = key_of(data.get("booking_id")) if "booking_id" in data else None

        if et == "booking.created":
            bd = data.get("booking") if isinstance(data.get("booking"), dict) else data
            rid = bd.get("booking_id", bd.get("id"))
            if rid is None:
                return
            b = self.get_booking(rid)
            changed = b.update(bd, self.hotel_date)
            if "comment" in changed:
                self.analyse_comment(b)
            if not quiet:
                self.log(f"New booking {b.label()}: {b.needed_type}, arrives {fmt(b.arrival)}"
                         f"{', step-free' if b.is_step_free else ''}{', comment: ' + repr(b.comment) if b.comment else ''}",
                         "event")
        elif et == "booking.changed":
            if bid is None:
                return
            b = self.get_booking(data.get("booking_id"))
            fields = self.change_fields(data)
            changed = b.update(fields, self.hotel_date)
            if "comment" in changed:
                self.analyse_comment(b)
            if not quiet:
                self.log(f"Booking {b.label()} changed: {json.dumps(fields)[:160]}", "event")
            self.rooms_due = True
        elif et == "booking.cancelled":
            if bid is None:
                return
            b = self.get_booking(data.get("booking_id"))
            b.status = "cancelled"
            b.known.add("status")
            if b.id in self.state["posted"]:
                self.state["posted"].pop(b.id, None)
                self.state.touch()
            if not quiet:
                self.log(f"Booking {b.label()} cancelled{' (room ' + b.posted_room + ' released)' if b.posted_room else ''}.", "event")
            b.posted_room = None
        elif et == "guest.arrived":
            if bid is None:
                return
            b = self.get_booking(data.get("booking_id"))
            # The event may carry booking details too: take whatever we don't know yet.
            extra = {k: v for k, v in data.items() if k in (
                "guest", "guest_name", "name", "room_type", "children", "step_free", "nights",
                "comment", "comments", "notes")}
            if extra and "comment" in b.update(extra, self.hotel_date, only_missing=True):
                self.analyse_comment(b)
            b.arrived = True
            b.arrived_today = True
            b.arrived_at = at
            if not quiet:
                b.arrived_real = time.monotonic()
            if b.status == "booked":
                b.status = "arrived"
            self.rooms_due = True
            if not b.details_known:
                b.lookup_next = 0.0            # ask for this booking right away
            if not quiet:
                self.log(f"Guest arrived: {b.label()} (room ready for them: {b.posted_room or 'none yet'})"
                         f"{'' if b.details_known else ' - booking details unknown, looking them up'}", "event")
        elif et == "guest.checked_out":
            b = self.get_booking(data.get("booking_id")) if bid else None
            room_key = key_of(data.get("room")) or (b.in_room if b else None)
            if b:
                b.status = "checked_out"
                b.known.add("status")
                b.in_room = None
            r = self.rooms.get(room_key or "")
            if r:
                r.occupied_by = None
                r.clean = False
                r.dirty_since = at if at is not None else self.now
            self.rooms_due = True
            if not quiet:
                self.log(f"Checked out: {b.label() if b else '?'} from room {room_key} (needs cleaning)", "event")
        elif et == "message.received":
            self.on_message(data, at)
        elif et == "cleaning.finished":
            room_key = key_of(data.get("room"))
            r = self.rooms.get(room_key or "")
            if r:
                r.clean = True
                r.cleaner_inside = False
            self.clean_sent.pop(room_key or "", None)
            self.rooms_due = True
            if not quiet:
                self.log(f"Room {room_key} is clean.", "event")
        elif et == "repair.finished":
            room_key = key_of(data.get("room"))
            if self.repair_active and self.repair_active["room"] == room_key:
                self.repair_active = None
            if not quiet:
                self.log(f"Repair finished in room {room_key}.", "event")
        elif et == "notice" or "notice" in et:
            self.on_notice(eid, data)
        else:
            if any(w in et for w in ("left", "gave_up", "no_show", "walked", "lost")) and bid:
                b = self.get_booking(data.get("booking_id"))
                b.status = "gone"
                self.count["guests_lost"] += 1
                self.log(f"Guest {b.label()} LEFT without a room ({et}).", "alert")
            elif "day" in et and ("finish" in et or "end" in et) and not self.replaying:
                self.finished = True
            if not quiet:
                self.log(f"Other event {et}: {json.dumps(data)[:160]}", "event")

    @staticmethod
    def change_fields(data: dict) -> dict:
        fields: dict = {}
        ch = data.get("changes", data.get("changed", data.get("fields")))
        if isinstance(ch, dict):
            for k, v in ch.items():
                if isinstance(v, dict) and any(x in v for x in ("to", "new", "value", "after")):
                    v = v.get("to", v.get("new", v.get("value", v.get("after"))))
                fields[k] = v
        elif isinstance(ch, list):
            for item in ch:
                if isinstance(item, dict) and ("field" in item or "name" in item):
                    fields[item.get("field", item.get("name"))] = item.get(
                        "to", item.get("new", item.get("value", item.get("after"))))
        if "field" in data:
            fields[data["field"]] = data.get("to", data.get("new", data.get("value", data.get("after"))))
        if isinstance(data.get("booking"), dict):
            fields.update(data["booking"])
        if not fields:
            fields = {k: v for k, v in data.items() if k not in ("booking_id", "id")}
        return fields

    # ================================================================= rooms
    def refresh_rooms(self, force: bool = False) -> None:
        since = time.monotonic() - self.last["rooms"]
        if not force and (since < 0.8 or (not self.rooms_due and since < 2.0)):
            return
        lst = self.call(self.api.rooms)
        self.last["rooms"] = time.monotonic()
        self.rooms_due = False
        for d in lst:
            if not isinstance(d, dict):
                continue
            tmp = Room(d)
            r = self.rooms.get(tmp.key)
            if r is None:
                self.rooms[tmp.key] = tmp
                r = tmp
                if not r.clean and r.free:
                    r.dirty_since = self.now
            else:
                was_clean = r.clean
                r.update(d)
                if was_clean and not r.clean:
                    r.dirty_since = self.now
        occupants = {}
        for r in self.rooms.values():
            if r.occupied_by:
                b = self.booking_by_occupant(r.occupied_by)
                if b:
                    # If the system shows a *reservation* as occupied_by, the guest
                    # is not actually in the room until they arrive.
                    if (b.status == "booked" and not b.arrived_today and b.arrival is not None
                            and b.checkout_due is None and b.posted_room == r.key):
                        continue
                    occupants[b.id] = r.key
        for b in self.bookings.values():
            new_room = occupants.get(b.id)
            if new_room and b.in_room != new_room:
                if b.in_room is None and b.arrived_today and not self.replaying:
                    self.count["checked_in"] += 1
                    self.log(f"{b.label()} is now in room {new_room}.", "action")
                b.arrived = True
                if b.status in ("booked", "arrived", "gone"):
                    b.status = "staying"
            b.in_room = new_room

    @staticmethod
    def _bid_of(d: dict):
        return d.get("booking_id", d.get("id"))

    def fetch_all_bookings(self) -> list:
        """The whole booking list, following its pages, whatever paging style the API uses.

        The first time, paging styles the answer doesn't name are tried once
        each; the one that brings new bookings is remembered for later."""
        first = self.call(self.api.bookings_page, "")
        page_items = [d for d in extract_list(first, "bookings") if isinstance(d, dict)]
        if not self.bookings_shape_logged:
            self.bookings_shape_logged = True
            self.describe_bookings_answer(first, page_items)
        items = list(page_items)
        ids = {str(self._bid_of(d)) for d in items}
        payload, page_no = first, 1
        # ?page= value of the page just read: known for the first page once we know if pages count from 0 or 1
        page_param = self.first_page_param
        while page_no < 40 and page_items:
            last_id = self._bid_of(page_items[-1])
            cands = next_page_requests(payload, self.api.base_url, page_no, len(items), len(page_items), last_id,
                                       last_page_param=page_param)
            if self.page_style == "none":
                cands = [c for c in cands if c[2]]                    # only what the answer asks for
            elif self.page_style:
                cands = [c for c in cands if c[0] in (self.page_style, "link")] or [c for c in cands if c[2]]
            got = None
            for style, path, _hinted in cands[:10]:
                try:
                    p = self.call(self.api.get_path, path)
                except APIError:
                    continue
                pi = [d for d in extract_list(p, "bookings") if isinstance(d, dict)]
                new = [d for d in pi if str(self._bid_of(d)) not in ids]
                if new:
                    got = (style, path, p, pi, new)
                    break
            if not got:
                break
            style, path, payload, page_items, new = got
            m = re.search(r"[?&]page=(\d+)", path)
            if m:
                if page_no == 1 and self.first_page_param is None:
                    self.first_page_param = int(m.group(1)) - 1   # page 2 is ?page=1 when pages count from 0
                page_param = int(m.group(1))
            if self.page_style != style:
                self.page_style = style
                self.log(f"The booking list comes in pages; reading them all (e.g. GET {path}).", "info")
            items += new
            ids.update(str(self._bid_of(d)) for d in new)
            page_no += 1
        if self.page_style is None:
            self.page_style = "none"
        if page_no > 1 and len(items) != self.bookings_count_logged:
            self.bookings_count_logged = len(items)
            self.log(f"Booking list: {len(items)} bookings on {page_no} pages.", "info")
        return items

    def describe_bookings_answer(self, payload, items: list) -> None:
        """Save the raw first page and say how it looks, so its exact format is never a guess."""
        try:
            os.makedirs("probe", exist_ok=True)
            with open(os.path.join("probe", "bookings_live.json"), "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except OSError:
            pass
        shape = (f"keys {sorted(payload.keys())}" if isinstance(payload, dict)
                 else f"a bare list")
        hints = paging_hints(payload)
        fields = sorted(items[0].keys()) if items else []
        self.log(f"Booking list answer: {shape}, {len(items)} bookings on the first page"
                 f"{', paging fields ' + json.dumps(hints)[:200] if hints else ''}. Booking fields: {fields}. "
                 f"(Saved to probe/bookings_live.json)", "info")

    def fill_unknown_bookings(self) -> None:
        """Get the details of bookings we only know by number (from an event).

        Without them a guest would get a guessed room: possibly too small or
        up the stairs. First re-read the booking list; then ask for the one
        booking (GET /bookings/<id>)."""
        unknown = [b for b in self.bookings.values() if b.active and not b.details_known]
        if not unknown:
            return
        nowr = time.monotonic()
        urgent = any(b.waiting for b in unknown)
        if nowr - self.last["bookings"] > (4 if urgent else 15):
            self.load_bookings()
            unknown = [b for b in unknown if not b.details_known]
        unknown.sort(key=lambda b: (not b.waiting, b.arrival if b.arrival is not None else 9999))
        asked = 0
        for b in unknown:
            if asked >= 2 or self.lookup_failures >= 4:
                break
            if nowr < b.lookup_next:
                continue
            b.lookups += 1
            b.lookup_next = nowr + (5 if b.waiting else 20) * min(b.lookups, 4)
            asked += 1
            try:
                p = self.call(self.api.booking, b.raw_id)
            except APIError as e:
                if e.status in (400, 404, 405):
                    self.lookup_failures += 1
                continue
            d = p
            if isinstance(p, dict):
                for k in ("booking", "data", "result"):
                    if isinstance(p.get(k), dict):
                        d = p[k]
                        break
            elif isinstance(p, list):
                d = next((x for x in p if isinstance(x, dict) and str(self._bid_of(x)) == b.id), None)
            if not isinstance(d, dict):
                continue
            self.lookup_failures = 0
            changed = b.update(d, self.hotel_date, only_missing=True)
            if "comment" in changed:
                self.analyse_comment(b)
            if b.details_known:
                self.log(f"Looked up booking {b.label()}: {b.needed_type}{', step-free' if b.is_step_free else ''}"
                         f"{', comment: ' + repr(b.comment) if b.comment else ''}", "event")
                self.rooms_due = True

    def load_bookings(self, initial: bool = False) -> None:
        lst = self.fetch_all_bookings()
        self.last["bookings"] = time.monotonic()
        for d in lst:
            if not isinstance(d, dict):
                continue
            rid = d.get("booking_id", d.get("id"))
            if rid is None:
                continue
            new = str(rid) not in self.bookings
            b = self.get_booking(rid)
            was_known = b.details_known
            changed = b.update(d, self.hotel_date, only_missing=not (initial or new))
            if (initial or new) and b.reported_room and not b.posted_room and b.status != "staying":
                b.posted_room = b.reported_room
            if "comment" in changed:
                self.analyse_comment(b)
            if new and not initial:
                self.log(f"Booking report shows a booking I had not seen: {b.label()}", "event")
            elif not new and not was_known and b.details_known and not self.replaying:
                self.log(f"Booking report gives the details of {b.label()}: {b.needed_type}"
                         f"{', step-free' if b.is_step_free else ''}"
                         f"{', comment: ' + repr(b.comment) if b.comment else ''}", "event")
                self.rooms_due = True

    def refresh_bookings(self) -> None:
        if time.monotonic() - self.last["bookings"] < 30:
            return
        self.load_bookings()

    # =============================================================== comments
    def analyse_comment(self, b: Booking) -> None:
        b.comment_rules = self.brain.comment_rules(b.comment, b.room_type, b.children)
        b.comment_llm = None
        if not b.comment.strip():
            return
        cached = self.state["comment_ai"].get(b.id)
        if cached and cached.get("comment") == b.comment:
            b.comment_llm = cached["result"]
            return
        if self.llm.enabled:
            fut = self.pool.submit(self.brain.comment_ai, b.comment, b.room_type, b.children, b.is_step_free)
            self.comment_jobs[b.id] = (b.comment, fut)
        if b.comment_rules.get("affects_room") and not self.replaying:
            self.log(f"Comment for {b.label()}: {b.comment!r} -> rules: {b.comment_rules['why']}", "ai")

    def collect_comment_ai(self) -> None:
        for bid, (comment, fut) in list(self.comment_jobs.items()):
            if not fut.done():
                continue
            self.comment_jobs.pop(bid)
            b = self.bookings.get(bid)
            try:
                res = fut.result()
            except Exception as e:
                self.log(f"AI could not read the comment of {bid} ({e}); using rules.", "warn")
                continue
            if b and b.comment == comment:
                b.comment_llm = res
                self.state["comment_ai"][bid] = {"comment": comment, "result": res}
                self.state.touch()
                if res.get("affects_room"):
                    self.log(f"Comment for {b.label()}: {comment!r} -> AI: {res.get('why')} "
                             f"{Brain.describe({k: v for k, v in res.items() if k not in ('why', 'affects_room')})}", "ai")

    # =============================================================== messages
    def on_message(self, data: dict, at: Optional[int]) -> None:
        mid = data.get("message_id", data.get("id"))
        if mid is None:
            return
        key = str(mid)
        if key in self.messages:
            return
        text = str(data.get("text", data.get("message", data.get("body", ""))) or "")
        bid = key_of(data.get("booking_id"))
        if bid and data.get("booking_id") is not None and str(data.get("booking_id")) not in self.bookings:
            self.get_booking(data.get("booking_id"))   # known by number only: fill_unknown_bookings asks for it
        done = key in self.state["replied"]
        m = {"id": key, "raw_id": mid, "booking_id": bid, "text": text, "at": at if at is not None else self.now,
             "seen": time.monotonic(), "rules": self.brain.message_rules(text), "future": None, "done": done,
             "next_try": 0.0, "tries": 0}
        if not done and self.llm.enabled:
            m["future"] = self.pool.submit(self.brain.message_ai, text, self.message_context(bid))
        self.messages[key] = m
        if not done:
            self.log(f"Message {key} from {bid}: {text[:140]!r}", "event")

    def message_context(self, bid: Optional[str]) -> str:
        b = self.bookings.get(bid or "")
        if not b:
            return "Unknown booking."
        where = (f"staying in room {b.in_room}" if b.in_room else
                 f"not arrived yet (expected {fmt(b.arrival)})")
        return (f"Guest {b.guest or '?'}, booked {b.needed_type}, {where}, children {b.children}, "
                f"step_free {b.is_step_free}. Hotel time {fmt(self.now)}.")

    def handle_messages(self) -> None:
        nowr = time.monotonic()
        for m in sorted(self.messages.values(), key=lambda x: (x["at"] or 0)):
            if m["done"] or m["next_try"] > nowr:
                continue
            ai = None
            fut = m["future"]
            if fut is not None:
                if fut.done():
                    try:
                        ai = fut.result()
                    except Exception as e:
                        self.log(f"AI failed on message {m['id']} ({e}); using rules.", "warn")
                else:
                    urgent = "safety" in m["rules"]["topics"]
                    if nowr - m["seen"] < (5 if urgent else 10):
                        continue
                    self.log(f"AI is slow on message {m['id']}; replying with rules.", "warn")
            self.answer_message(m, ai)

    def answer_message(self, m: dict, ai: Optional[dict]) -> None:
        res = m.get("result") or Brain.merge_message(m["rules"], ai, m["text"])
        m["result"] = res
        topics, escalate = res["topics"], res["escalate"]
        b = self.bookings.get(m["booking_id"] or "")
        if not m.get("actions_done"):
            m["actions_done"] = True
            room_key = b.in_room if b else None
            if room_key is None:
                room_key = self.room_of_guest(m["booking_id"], b)
            if room_key is None and res.get("room_mentioned") in self.rooms:
                room_key = res["room_mentioned"]
            m["repair_sent"] = False
            if res.get("needs_repair") and room_key:
                m["repair_sent"] = self.queue_repair(room_key, f"message {m['id']}: {m['text'][:50]}",
                                                     0 if "safety" in topics else 1)
            if b and res.get("room_requirement"):
                b.message_constraints = merge_constraints(b.message_constraints, res["room_requirement"])
                self.state["message_constraints"][b.id] = b.message_constraints
                self.state.touch()
                self.log(f"Message changes what room suits {b.label()}: {res['room_requirement'].get('why')}", "ai")
            if b and not b.arrived:
                if "early_checkin" in topics:
                    b.early = True
                t = parse_time(res.get("new_arrival_time"), None) if res.get("new_arrival_time") else None
                if t is not None and 0 <= t < 1440:
                    if t < (self.now or 0) - 60:
                        t += 1440 if t < 6 * 60 else 0
                    b.arrival = t
                    b.known.add("arrival")
        text = res.get("reply") if (safe_reply(res.get("reply")) and not m.get("use_template")) else \
            template_reply(topics, m.get("repair_sent", False), b.guest if b else "", m["text"])
        try:
            if not self.dry_run:
                self.call(self.api.reply, m["raw_id"], text, topics, escalate)
            m["done"] = True
            self.state["replied"][m["id"]] = {"topics": topics, "escalate": escalate, "text": text}
            self.state.touch()
            self.count["replies"] += 1
            self.count["escalated"] += int(escalate)
            late = (self.now - m["at"]) if (self.now is not None and m["at"] is not None) else None
            self.log(f"Replied to {m['id']} [{res['source']}] topics={topics} escalate={escalate}"
                     f"{f' after {late} min' if late is not None else ''}: {text[:110]!r}", "action")
        except APIError as e:
            m["tries"] += 1
            body = e.text.lower()
            if e.status == 409 or "already" in body:
                m["done"] = True
                self.state["replied"][m["id"]] = {"topics": topics, "escalate": escalate, "text": "(already)"}
                self.state.touch()
                self.log(f"Message {m['id']} was already answered.", "info")
            elif 400 <= e.status < 500 and e.status != 429:
                if m["tries"] >= 3:
                    m["done"] = True
                    self.banner("COULD NOT REPLY", [f"message {m['id']}: {e}",
                                                    "Reply by hand: python hotelctl.py reply ..."])
                else:
                    m["use_template"] = True
                    m["next_try"] = time.monotonic() + 2
                    self.log(f"Reply to {m['id']} refused ({e}); retrying with a template.", "warn")
            else:
                m["next_try"] = time.monotonic() + 2
                self.log(f"Reply to {m['id']} failed ({e}); retrying.", "warn")

    # ================================================================ notice
    def on_notice(self, eid: str, data: dict) -> None:
        text = str(data.get("text", data.get("message", data.get("notice", ""))) or json.dumps(data))
        saved = self.state["notices"].get(eid)
        if saved and saved.get("applied"):
            self.log(f"Notice (handled before restart): {text}", "warn")
            return
        deadline = data.get("deadline")
        rules_act = self.brain.notice_rules(text, self.now)
        entry = {"eid": eid, "text": text, "deadline": deadline or rules_act.get("deadline"),
                 "rules": rules_act, "future": None, "seen": time.monotonic(), "applied_rules": False}
        if self.llm.enabled:
            entry["future"] = self.pool.submit(self.brain.notice_ai, text, self.notice_context())
        self.pending_notices.append(entry)
        self.state["notices"][eid] = {"text": text, "deadline": entry["deadline"], "applied": False}
        self.state.touch()
        self.banner("NOTICE FROM MANAGEMENT" + (f"  -  deadline {entry['deadline']}" if entry["deadline"] else ""),
                    [text[i:i + 66] for i in range(0, len(text), 66)] +
                    ["", "The program will act on it automatically. Check what it does below.",
                     "Fix anything by hand with hotelctl.py (see README)."])

    def notice_context(self) -> str:
        lines = [f"Hotel time {fmt(self.now)}. Cleaners: {self.cleaners_total}."]
        for r in sorted(self.rooms.values(), key=lambda x: x.key):
            b = self.booking_by_occupant(r.occupied_by)
            lines.append(f"room {r.key} floor {r.floor} {r.type}: "
                         f"{('guest ' + b.id + ' ' + (b.guest or '')) if b else ('occupied' if r.occupied_by else 'free')}"
                         f", {'clean' if r.clean else 'dirty'}")
        for b in self.bookings.values():
            if b.active and not b.in_room:
                lines.append(f"booking {b.id} {b.guest} {b.needed_type} arrives {fmt(b.arrival)} step_free={b.is_step_free}")
        return "\n".join(lines[:80])

    def handle_notices(self) -> None:
        for entry in list(self.pending_notices):
            fut = entry["future"]
            if fut is None:
                self.apply_notice(entry, entry["rules"])
                self.pending_notices.remove(entry)
                continue
            if fut.done():
                try:
                    act = fut.result()
                except Exception as e:
                    self.log(f"AI could not read the notice ({e}); using rules.", "warn")
                    act = entry["rules"]
                self.apply_notice(entry, act)
                self.pending_notices.remove(entry)
            elif time.monotonic() - entry["seen"] > 12 and not entry["applied_rules"]:
                self.log("AI is slow on the notice; acting on rules now, will add the AI's view when ready.", "warn")
                self.apply_notice(entry, entry["rules"])
                entry["applied_rules"] = True

    def apply_notice(self, entry: dict, act: dict) -> None:
        until = parse_time(act.get("close_until")) if act.get("close_until") else None
        to_close = {str(r) for r in act.get("close_rooms", []) if str(r) in self.rooms}
        for f in act.get("close_floors", []):
            to_close |= {r.key for r in self.rooms.values() if r.floor == int(f)}
        done = []
        no_entry = bool(re.search(r"gas|fire|smoke|electric|asbestos|unsafe|danger|structur|collapse|contamin|"
                                  r"do not enter|don't enter|no one (may|should|can) enter|keep out|sealed",
                                  entry["text"], re.I))
        for rk in sorted(to_close):
            self.closures[rk] = {"until": until, "evacuate": bool(act.get("evacuate")), "reason": "notice",
                                 "no_entry": no_entry}
        if to_close:
            done.append(f"closed rooms {', '.join(sorted(to_close))}"
                        f"{' until ' + fmt(until) if until else ''}"
                        f"{' and moving guests out' if act.get('evacuate') else ''}")
        if act.get("cleaners_available") is not None:
            self.state["cleaners_total"] = int(act["cleaners_available"])
            done.append(f"cleaners now {act['cleaners_available']}")
        if act.get("repair_available") is not None:
            self.state["repair_available"] = bool(act["repair_available"])
            done.append(f"repair person {'available' if act['repair_available'] else 'NOT available'}")
        for rk in act.get("priority_clean_rooms", []):
            if str(rk) in self.rooms:
                self.priority_clean.add(str(rk))
        if act.get("priority_clean_rooms"):
            done.append(f"urgent cleaning {act['priority_clean_rooms']}")
        for rk in act.get("repair_rooms", []):
            if str(rk) in self.rooms:
                self.queue_repair(str(rk), "notice", 0)
        if act.get("repair_rooms"):
            done.append(f"repairs {act['repair_rooms']}")
        for a in act.get("assignments", []):
            bid, rk = key_of(a.get("booking_id")), key_of(a.get("room"))
            if bid in self.bookings and rk in self.rooms:
                self.pinned[bid] = rk
                done.append(f"{bid} must get room {rk}")
        for u in act.get("booking_updates", []):
            bid = key_of(u.get("booking_id"))
            if bid in self.bookings:
                ov = self.state["overrides"].setdefault(bid, {})
                if u.get("step_free") is not None:
                    ov["step_free"] = bool(u["step_free"])
                if u.get("room_type"):
                    ov["room_type"] = u["room_type"]
                self.bookings[bid].override = dict(ov)
                done.append(f"booking {bid} updated {ov}")
        self.state["notices"].setdefault(entry["eid"], {})["applied"] = True
        self.state["notices"][entry["eid"]]["actions"] = act
        self.state.touch()
        lines = [f"Understood by {act.get('source', '?')}: {act.get('summary', '')[:150]}"]
        lines += [f"Doing: {d}" for d in done] or ["Doing: nothing automatic."]
        if act.get("human_action"):
            lines.append(f"YOU should: {act['human_action']}")
        lines.append("Wrong? e.g.  python hotelctl.py open --floor 2   |   python hotelctl.py close --room 204 --evacuate")
        self.banner("NOTICE - ACTIONS", lines)

    # ================================================================= moves
    def move_reason(self, b: Booking, room: Room) -> Optional[str]:
        """Why b may not stay in (or be moved to) this room. None = fine."""
        cl = self.closures.get(room.key)
        if cl and cl.get("evacuate") and self.is_closed(room.key):
            return "room closed by notice"
        if rank(room.type) < rank(b.needed_type):
            return f"booked {b.needed_type} but is in a {room.type}"
        if b.is_step_free and room.floor != 1:
            return "step-free guest must be on floor 1"
        if b.constraints["needs_floor1"] and room.floor != 1:
            return "guest cannot use stairs"
        if b.id in self.pinned and self.pinned[b.id] != room.key:
            return f"must be in room {self.pinned[b.id]}"
        return None

    def mover_is_urgent(self, bid: str) -> bool:
        reason = self.movers.get(bid, "")
        return "notice" in reason or "hand" in reason or "must be in room" in reason

    def compute_movers(self) -> None:
        movers = {}
        for b in self.bookings.values():
            if not b.active or not b.in_room:
                continue
            room = self.rooms.get(b.in_room)
            if room is None:
                continue
            reason = self.move_reason(b, room)
            if reason:
                movers[b.id] = reason
                if b.id not in self.movers:
                    self.log(f"{b.label()} has to move out of {room.key}: {reason}.", "warn")
        self.movers = movers

    # ============================================================ assignment
    def plan_and_assign(self) -> None:
        if self.paused or self.now is None:
            return
        cands = []
        for b in self.bookings.values():
            if (b.waiting and b.arrived_at is not None and self.now - b.arrived_at >= GIVE_UP_MIN
                    and time.monotonic() - self.last["rooms"] < 3):
                # The hotel sends no event when a guest gives up; after 30 minutes they are gone.
                # Stop holding rooms for them (and stop moving others around for them).
                b.status = "gone"
                self.count["guests_lost"] += 1
                self.state["posted"].pop(b.id, None)
                self.state.touch()
                b.posted_room = None
                self.log(f"{b.label()} waited {self.now - b.arrived_at} min without a room and has left.", "alert")
            if not b.active:
                continue
            if b.id in self.movers:
                cands.append(b)
            elif b.in_room or b.status == "staying":
                continue
            elif not b.details_known and not (
                    b.waiting and (b.lookups > 0 or self.lookup_failures >= 4
                                   or self.now - (b.arrived_at or self.now) >= UNKNOWN_HOLD_MIN)):
                # Only known by number: don't guess a room. A waiting guest is planned once
                # their booking has been asked for (see fill_unknown_bookings), and then gets
                # the safest room if the details are still missing (see Planner.pair_cost).
                continue
            elif b.waiting or b.early:
                cands.append(b)
            elif b.arrived and not b.arrived_today:
                continue
            elif b.arrival is not None and b.arrival > DAY_END + 60:
                continue  # not today
            else:
                cands.append(b)
        plan = self.planner.plan(cands)
        self.planned_for = {}
        nowr = time.monotonic()
        for b in sorted(cands, key=lambda x: -self.planner.urgency(x)):
            rk = plan.get(b.id)
            b.planned_room = rk
            mover = b.id in self.movers
            if rk:
                self.planned_for[rk] = b
            if rk is None:
                if (b.waiting or mover) and nowr - b.no_room_warned > 20:
                    b.no_room_warned = nowr
                    self.log(f"No suitable room for {b.label()} right now "
                             f"({'moving' if mover else 'waiting'}). Will keep trying.", "alert")
                continue
            room = self.rooms[rk]
            ready = self.ready_for(room, b)
            since_real = max(b.first_posted_real, b.arrived_real)
            since_hotel = max(x for x in (b.first_posted_hotel, b.arrived_at, -1) if x is not None)
            if (b.waiting and not mover and b.posted_room == rk and ready and b.first_posted_real
                    and nowr - since_real >= REJECT_AFTER_S
                    and self.last["rooms"] - since_real >= 1.0
                    and (since_hotel < 0 or self.now - since_hotel >= REJECT_AFTER_MIN)):
                # We gave a ready room, the guest is at the desk, yet they are not in it:
                # the hotel refused it (too small, stairs, ...). Never offer it again.
                b.rejected_rooms.add(rk)
                b.lookup_next = 0.0
                self.count["rejected"] += 1
                self.log(f"The hotel did not let {b.label()} into room {rk} ({room.type}, floor {room.floor}); "
                         f"the room must not suit them. Choosing another room"
                         f"{'' if b.details_known else ' and asking for their booking again'}.", "alert")
                self.rooms_due = True
                continue
            if b.waiting and b.arrived_at is not None and self.now - b.arrived_at >= 10:
                if nowr - self.wait_warned.get(b.id, 0) > 15:
                    self.wait_warned[b.id] = nowr
                    self.log(f"{b.label()} has waited {self.now - b.arrived_at} min (leaves at 30). Room {rk} "
                             f"{'ready' if ready else 'not ready yet'}.", "alert")
            if not ready:
                stale = (b.posted_room and b.posted_room != rk and b.posted_room in self.rooms
                         and self.move_reason(b, self.rooms[b.posted_room]) is not None)
                if stale and room.free and not b.arrived and nowr >= b.cooldown_until \
                        and not self.posted_owner(rk, exclude=b.id):
                    self.log(f"Reservation {b.posted_room} for {b.label()} is no longer valid; "
                             f"switching to {rk} (being cleaned).", "warn")
                    self.post_assign(b, rk)
                continue
            soon = b.arrival is None or b.arrival - self.now <= self.cfg.lookahead_min
            if not (b.waiting or mover or b.early or soon):
                continue
            if b.posted_room == rk and not mover:
                if not b.waiting or nowr - b.posted_real < 8:
                    continue
            if nowr < b.cooldown_until:
                continue
            other = self.posted_owner(rk, exclude=b.id)
            if other:
                o_rk = plan.get(other.id)
                if o_rk and o_rk != rk and self.ready_for(self.rooms[o_rk], other):
                    self.post_assign(other, o_rk)
                elif not (b.waiting or mover):
                    continue
            self.post_assign(b, rk)

    def post_assign(self, b: Booking, rk: str) -> None:
        room = self.rooms[rk]
        mover = b.id in self.movers
        old = b.in_room
        try:
            if not self.dry_run:
                self.call(self.api.assign, b.raw_id, room.raw_id)
        except APIError as e:
            b.cooldown_until = time.monotonic() + 3
            self.log(f"Could not give room {rk} to {b.label()}: {e}", "warn")
            return
        first_time = b.posted_room != rk
        b.posted_room = rk
        b.posted_real = time.monotonic()
        if first_time or not b.first_posted_real:
            b.first_posted_real = b.posted_real
            b.first_posted_hotel = self.now
        self.state["posted"][b.id] = rk
        self.state.touch()
        self.rooms_due = True
        cons = b.constraints
        extra = f" [comment: {cons['why']}]" if cons["affects_room"] and cons["why"] else ""
        if mover:
            self.count["moves"] += 1
            self.log(f"MOVED {b.label()} from {old} to {rk} ({self.movers[b.id]}).", "action")
            if old in self.rooms:
                self.rooms[old].occupied_by = None
                self.rooms[old].clean = False
                self.rooms[old].dirty_since = self.now
            room.occupied_by = b.id
            b.in_room = rk
            self.movers.pop(b.id, None)
        elif not first_time:
            return  # same room sent again to nudge the check-in
        elif b.waiting:
            self.count["assigned"] += 1
            self.log(f"Gave room {rk} ({room.type}, floor {room.floor}) to waiting guest {b.label()}{extra}.", "action")
        else:
            self.count["assigned"] += 1
            self.log(f"Room {rk} ({room.type}, floor {room.floor}) ready for {b.label()} "
                     f"arriving {fmt(b.arrival)}{extra}.", "action")

    # ============================================================== cleaning
    def handle_cleaning(self) -> None:
        if self.paused:
            return
        nowr = time.monotonic()
        for rk, t in list(self.clean_sent.items()):
            r = self.rooms.get(rk)
            if r is None or r.clean or (not r.cleaner_inside and nowr - t > 8):
                self.clean_sent.pop(rk, None)
        busy = sum(1 for r in self.rooms.values() if r.cleaner_inside)
        busy += sum(1 for rk in self.clean_sent if not self.rooms[rk].cleaner_inside)
        free = self.cleaners_total - busy
        if free <= 0 or nowr < self.cleaner_block_until:
            return
        need = {}
        for r in self.rooms.values():
            if r.clean or not r.free or r.cleaner_inside or r.key in self.clean_sent:
                continue
            if self.clean_cooldown.get(r.key, 0) > nowr:
                continue
            closed = self.is_closed(r.key)
            if closed and r.key not in self.priority_clean and self.closures[r.key].get("no_entry"):
                continue
            b = self.planned_for.get(r.key)
            if closed and r.key not in self.priority_clean:
                p = (5, r.dirty_since or 0)
            elif b and (b.waiting or b.id in self.movers):
                p = (0, 0)
            elif r.key in self.priority_clean:
                p = (1, 0)
            elif b:
                arr = b.arrival if b.arrival is not None else (self.now or 0)
                p = (2 if arr - (self.now or 0) <= 120 or b.early else 3, arr)
            else:
                p = (4, r.dirty_since or 0)
            need[r.key] = p
        for rk in sorted(need, key=need.get)[:free]:
            self.post_clean(rk)
            if time.monotonic() < self.cleaner_block_until:
                break

    def post_clean(self, rk: str) -> None:
        r = self.rooms[rk]
        try:
            if not self.dry_run:
                self.call(self.api.clean, r.raw_id)
        except APIError as e:
            body = e.text.lower()
            if e.status == 409 or any(w in body for w in BUSY_WORDS):
                self.cleaner_block_until = time.monotonic() + 3
            self.clean_cooldown[rk] = time.monotonic() + 6
            self.log(f"Cleaner not sent to {rk}: {e}", "warn")
            self.rooms_due = True
            return
        self.clean_sent[rk] = time.monotonic()
        self.priority_clean.discard(rk)
        self.count["cleans"] += 1
        b = self.planned_for.get(rk)
        self.log(f"Cleaner sent to room {rk}" + (f" (for {b.label()}, arrives {fmt(b.arrival)})" if b else "") + ".",
                 "action")
        self.rooms_due = True

    # =============================================================== repairs
    def queue_repair(self, rk: str, reason: str, priority: int) -> bool:
        if rk not in self.rooms:
            return False
        if self.repair_active and self.repair_active["room"] == rk:
            return True
        for q in self.repair_queue:
            if q["room"] == rk:
                q["priority"] = min(q["priority"], priority)
                return True
        self.repair_queue.append({"room": rk, "reason": reason, "priority": priority, "at": self.now or 0,
                                  "fails": 0})
        self.log(f"Repair needed in room {rk} ({reason}).", "info")
        return True

    def handle_repairs(self) -> None:
        if self.paused or not self.repair_queue or not self.state["repair_available"]:
            return
        if self.repair_active:
            if (self.now or 0) - self.repair_active["started"] < 55:
                return
            self.repair_active = None  # no 'finished' event seen; try again
        if time.monotonic() < self.repair_block_until:
            return
        self.repair_queue.sort(key=lambda q: (q["priority"], q["at"]))
        item = self.repair_queue[0]
        r = self.rooms[item["room"]]
        try:
            if not self.dry_run:
                self.call(self.api.repair, r.raw_id)
        except APIError as e:
            body = e.text.lower()
            self.repair_block_until = time.monotonic() + 4
            if not (e.status == 409 or any(w in body for w in BUSY_WORDS)):
                item["fails"] += 1
                if item["fails"] >= 3:
                    self.repair_queue.pop(0)
                    self.log(f"Gave up on repair in {item['room']}: {e}", "alert")
                    return
            self.log(f"Repair person not sent to {item['room']}: {e}", "warn")
            return
        self.repair_queue.pop(0)
        item["started"] = self.now or 0
        self.repair_active = item
        self.count["repairs"] += 1
        waited = (self.now or 0) - item["at"]
        self.log(f"Repair person sent to room {item['room']} ({item['reason']}, waited {waited} min).", "action")

    # ============================================================== commands
    def read_commands(self) -> None:
        path = self.cfg.commands_file
        if not os.path.exists(path):
            return
        size = os.path.getsize(path)
        off = int(self.state["commands_offset"] or 0)
        if size < off:
            off = 0
        if size == off:
            return
        with open(path, "rb") as f:
            f.seek(off)
            chunk = f.read()
        nl = chunk.rfind(b"\n")
        if nl < 0:
            return
        self.state["commands_offset"] = off + nl + 1
        for line in chunk[:nl + 1].decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                self.run_command(json.loads(line))
            except APIError as e:
                self.log(f"Command failed: {line} -> {e}", "warn")
            except Exception as e:
                self.log(f"Bad command {line!r}: {e}", "warn")

    def run_command(self, c: dict) -> None:
        cmd = c.get("cmd")
        self.log(f"Command from you: {json.dumps(c)}", "info")
        rooms = [str(r) for r in c.get("rooms", [])]
        for f in c.get("floors", []):
            rooms += [r.key for r in self.rooms.values() if r.floor == int(f)]
        if cmd == "close":
            until = parse_time(c.get("until")) if c.get("until") else None
            for rk in rooms:
                self.closures[rk] = {"until": until, "evacuate": bool(c.get("evacuate")), "reason": "manual"}
            self.state.touch()
        elif cmd == "open":
            for rk in rooms:
                self.closures.pop(rk, None)
            self.state.touch()
        elif cmd == "cleaners":
            self.state["cleaners_total"] = int(c["n"])
        elif cmd == "repair_available":
            self.state["repair_available"] = bool(c["on"])
        elif cmd == "assign":
            bid, rk = str(c["booking_id"]), str(c["room"])
            b = self.get_booking(c["booking_id"])
            self.pinned[bid] = rk
            self.state.touch()
            if rk in self.rooms:
                if b.in_room and b.in_room != rk:
                    self.movers[b.id] = "moved by hand"
                self.post_assign(b, rk)
        elif cmd == "unpin":
            self.pinned.pop(str(c["booking_id"]), None)
            self.state.touch()
        elif cmd == "clean":
            for rk in rooms:
                self.priority_clean.add(rk)
                if rk in self.rooms:
                    self.post_clean(rk)
        elif cmd == "repair":
            for rk in rooms:
                self.queue_repair(rk, "by hand", 0)
        elif cmd == "reply":
            mid = str(c["message_id"])
            raw = self.messages[mid]["raw_id"] if mid in self.messages else c["message_id"]
            self.call(self.api.reply, raw, c["text"], c.get("topics", []), bool(c.get("escalate")))
            if mid in self.messages:
                self.messages[mid]["done"] = True
            self.state["replied"][mid] = {"topics": c.get("topics", []), "escalate": bool(c.get("escalate")),
                                          "text": c["text"]}
            self.state.touch()
            self.log(f"Manual reply sent to {mid}.", "action")
        elif cmd == "booking":
            bid = str(c["booking_id"])
            ov = self.state["overrides"].setdefault(bid, {})
            for k in ("step_free", "room_type"):
                if c.get(k) is not None:
                    ov[k] = c[k]
            if c.get("needs_floor1") is not None:
                ov["constraints"] = {"needs_floor1": bool(c["needs_floor1"]), "affects_room": True, "why": "manual"}
            self.get_booking(c["booking_id"]).override = dict(ov)
            self.state.touch()
        elif cmd == "pause":
            self.state["paused"] = True
            self.log("Automatic actions PAUSED. Events and messages are still read; replies still sent.", "alert")
        elif cmd == "resume":
            self.state["paused"] = False
            self.log("Automatic actions resumed.", "info")
        elif cmd == "status":
            self.print_status(force=True, detail=True)
        elif cmd == "note":
            self.log(f"NOTE: {c.get('text')}", "info")
        else:
            self.log(f"Unknown command {cmd}", "warn")

    # ================================================================ status
    def print_status(self, force: bool = False, detail: bool = False) -> None:
        if not force and time.monotonic() - self.last["print"] < 15:
            return
        self.last["print"] = time.monotonic()
        rs = list(self.rooms.values())
        occ = sum(1 for r in rs if r.occupied_by)
        ready = sum(1 for r in rs if r.ready and not self.is_closed(r.key))
        dirty = sum(1 for r in rs if not r.clean and r.free)
        cleaning = sum(1 for r in rs if r.cleaner_inside)
        pending = [b for b in self.bookings.values() if b.active and not b.in_room and not b.arrived
                   and (b.arrival is None or b.arrival <= DAY_END + 60)]
        waiting = [b for b in self.bookings.values() if b.waiting]
        open_msgs = sum(1 for m in self.messages.values() if not m["done"])
        closed = sorted(k for k in self.closures if self.is_closed(k))
        rep = (f"{self.repair_active['room']}" if self.repair_active else "idle") + \
              (f" (+{len(self.repair_queue)} queued)" if self.repair_queue else "")
        self.log(f"STATUS rooms: {occ} occupied, {ready} ready, {dirty} dirty, {cleaning} being cleaned | "
                 f"arrivals to come: {len(pending)} | waiting: {len(waiting)} | open messages: {open_msgs} | "
                 f"repair: {rep}" + (f" | closed: {','.join(closed)}" if closed else "") +
                 (" | PAUSED" if self.paused else ""), "status")
        if detail:
            for r in sorted(rs, key=lambda x: x.key):
                b = self.booking_by_occupant(r.occupied_by)
                plan = self.planned_for.get(r.key)
                self.log(f"   {r.key} f{r.floor} {r.type:<6} {'clean' if r.clean else 'DIRTY'}"
                         f"{' cleaner-in' if r.cleaner_inside else ''}{' CLOSED' if self.is_closed(r.key) else ''}"
                         f" | in: {b.label() if b else (r.occupied_by or '-')}"
                         f" | next: {plan.label() + ' @' + fmt(plan.arrival) if plan else '-'}", "status")
            for b in waiting:
                self.log(f"   WAITING {b.label()} since {fmt(b.arrived_at)} planned {b.planned_room}", "status")
