"""Hotel data: rooms, bookings, times. Everything is normalised here so the
rest of the program never cares how the API spells things."""
import re
from datetime import date
from typing import Any, Optional

TYPE_RANK = {"single": 1, "double": 2, "family": 3}
RANK_TYPE = {v: k for k, v in TYPE_RANK.items()}
DAY_START = 6 * 60   # 06:00
DAY_END = 22 * 60    # 22:00

_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


# ----------------------------------------------------------------- time
def parse_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    m = _DATE.search(str(value))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def parse_time(value: Any, ref_date: Optional[date] = None) -> Optional[int]:
    """Minutes since midnight of the current hotel day.

    "09:30" -> 570. "2026-12-19T11:00" with ref_date 2026-12-18 -> 2100 (tomorrow).
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value)
    m = _CLOCK.search(s)
    if not m:
        try:
            return int(float(s))
        except ValueError:
            return None
    mins = int(m.group(1)) * 60 + int(m.group(2))
    d = parse_date(s)
    if d and ref_date:
        mins += (d - ref_date).days * 1440
    return mins


def fmt(mins: Optional[int]) -> str:
    if mins is None:
        return "--:--"
    day, rest = divmod(int(mins), 1440)
    h, m = divmod(rest, 60)
    extra = f"+{day}d" if day > 0 else ""
    return f"{h:02d}:{m:02d}{extra}"


# ----------------------------------------------------------------- rooms
def norm_type(value: Any) -> Optional[str]:
    s = str(value or "").lower()
    if not s:
        return None
    if "fam" in s or "suite" in s or "triple" in s or "quad" in s:
        return "family"
    if "doub" in s or "twin" in s or "queen" in s or "king" in s:
        return "double"
    if "sing" in s:
        return "single"
    return None


def type_from_number(room: Any) -> Optional[str]:
    digits = re.sub(r"\D", "", str(room))
    if not digits:
        return None
    last = digits[-1]
    return {"1": "single", "2": "single", "3": "double", "4": "double", "5": "family"}.get(last)


def floor_from_number(room: Any) -> Optional[int]:
    digits = re.sub(r"\D", "", str(room))
    if len(digits) >= 3:
        return int(digits[:-2])
    return None


def rank(room_type: Optional[str]) -> int:
    return TYPE_RANK.get(room_type or "", 1)


def key_of(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        for k in ("booking_id", "id", "room", "number", "guest", "name"):
            if value.get(k) not in (None, ""):
                return str(value[k])
        return None
    return str(value)


def as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "y", "clean")
    return bool(value)


class Room:
    def __init__(self, raw: dict):
        self.raw_id: Any = None
        self.key = ""
        self.floor = 0
        self.type = "single"
        self.occupied_by: Optional[str] = None
        self.occupied_raw: Any = None
        self.clean = True
        self.cleaner_inside = False
        self.dirty_since: Optional[int] = None
        self.update(raw)

    def update(self, d: dict) -> None:
        rid = d.get("room", d.get("number", d.get("room_number", d.get("id"))))
        if isinstance(rid, dict):
            rid = rid.get("number") or rid.get("room")
        self.raw_id = rid
        self.key = str(rid)
        self.floor = int(d.get("floor") or floor_from_number(rid) or 0)
        self.type = norm_type(d.get("type") or d.get("room_type")) or type_from_number(rid) or "single"
        occ = d.get("occupied_by", d.get("guest", d.get("booking_id")))
        self.occupied_raw = occ
        self.occupied_by = key_of(occ)
        if "clean" in d:
            self.clean = as_bool(d.get("clean"))
        elif "dirty" in d:
            self.clean = not as_bool(d.get("dirty"))
        elif "status" in d:
            self.clean = "dirty" not in str(d.get("status")).lower()
        self.cleaner_inside = as_bool(d.get("cleaner_inside", d.get("cleaning", False)))

    @property
    def free(self) -> bool:
        return self.occupied_by is None

    @property
    def ready(self) -> bool:
        """Free, clean and no cleaner inside: a guest can walk in right now."""
        return self.free and self.clean and not self.cleaner_inside

    def __repr__(self) -> str:
        return f"Room({self.key} f{self.floor} {self.type} occ={self.occupied_by} clean={self.clean})"


# --------------------------------------------------------------- bookings
def norm_status(value: Any) -> str:
    s = str(value or "").lower().replace("-", "_").replace(" ", "_")
    if not s:
        return "booked"
    if "cancel" in s:
        return "cancelled"
    if "checked_out" in s or "checkedout" in s or "departed" in s or s in ("left", "completed", "done"):
        return "checked_out"
    if "no_show" in s or "noshow" in s or "gave_up" in s or "walked" in s or s == "lost":
        return "gone"
    if any(k in s for k in ("in_house", "checked_in", "staying", "occupied", "inhouse")):
        return "staying"
    if "arriv" in s and "not" not in s:
        return "arrived"
    return "booked"


def empty_constraints() -> dict:
    return {
        "affects_room": False,
        "needs_floor1": False,
        "min_type": None,
        "preferred_floors": [],
        "avoid_floors": [],
        "preferred_rooms": [],
        "avoid_rooms": [],
        "prefer_high": False,
        "prefer_low": False,
        "same_floor_as": None,
        "why": "",
    }


def merge_constraints(*parts: Optional[dict]) -> dict:
    out = empty_constraints()
    whys = []
    for p in parts:
        if not p:
            continue
        out["affects_room"] = out["affects_room"] or bool(p.get("affects_room"))
        out["needs_floor1"] = out["needs_floor1"] or bool(p.get("needs_floor1"))
        mt = norm_type(p.get("min_type"))
        if mt and rank(mt) > rank(out["min_type"] or "single") or (mt and not out["min_type"]):
            out["min_type"] = mt
        for k in ("preferred_floors", "avoid_floors", "preferred_rooms", "avoid_rooms"):
            for v in p.get(k) or []:
                v = str(v) if "rooms" in k else _int_or_none(v)
                if v is not None and v not in out[k]:
                    out[k].append(v)
        out["prefer_high"] = out["prefer_high"] or bool(p.get("prefer_high"))
        out["prefer_low"] = out["prefer_low"] or bool(p.get("prefer_low"))
        if p.get("same_floor_as"):
            out["same_floor_as"] = str(p["same_floor_as"])
        if p.get("why"):
            whys.append(str(p["why"]))
    out["why"] = "; ".join(whys)
    if out["prefer_high"] and out["prefer_low"]:
        out["prefer_high"] = out["prefer_low"] = False
    return out


def _int_or_none(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


class Booking:
    FIELDS = ("guest", "room_type", "children", "step_free", "nights", "status", "room", "comment",
              "arrival_time", "checkout_due")

    def __init__(self, raw_id: Any):
        self.raw_id = raw_id
        self.id = str(raw_id)
        self.guest = ""
        self.room_type = "single"
        self.children = 0
        self.step_free = False
        self.nights = 1
        self.status = "booked"
        self.reported_room: Optional[str] = None  # room the booking report / events say
        self.comment = ""
        self.arrival: Optional[int] = None
        self.checkout_due: Optional[int] = None
        # Our own bookkeeping
        self.arrived = False          # guest.arrived seen
        self.arrived_at: Optional[int] = None
        self.arrived_today = False
        self.in_room: Optional[str] = None  # room the guest is physically in (from /rooms)
        self.posted_room: Optional[str] = None  # last room we sent to POST /assign
        self.posted_real = 0.0
        self.planned_room: Optional[str] = None
        self.early = False            # asked for early check-in
        self.comment_rules: Optional[dict] = None
        self.comment_llm: Optional[dict] = None
        self.message_constraints: Optional[dict] = None
        self.override: dict = {}      # manual / notice changes
        self.known: set = set()       # fields we have a value for
        self.cooldown_until = 0.0
        self.no_room_warned = 0.0
        self.arrived_real = 0.0       # monotonic time we saw guest.arrived (0 = replayed)
        self.first_posted_real = 0.0  # monotonic time we first sent posted_room
        self.first_posted_hotel: Optional[int] = None
        self.rejected_rooms: set = set()  # rooms the hotel did not let this guest into
        self.lookup_next = 0.0        # when we may ask the API for this booking again
        self.lookups = 0

    # -- loading
    def update(self, d: dict, ref_date: Optional[date] = None, only_missing: bool = False) -> set:
        """Apply fields from the API. Returns the set of fields that changed."""
        changed = set()

        def put(attr, value):
            if value is None:
                return
            # The booking report can be an hour old: it only fills gaps and
            # never overwrites something we learned from a newer event.
            if only_missing and attr in self.known:
                return
            self.known.add(attr)
            if getattr(self, attr) != value:
                setattr(self, attr, value)
                changed.add(attr)

        if "guest" in d or "guest_name" in d or "name" in d:
            g = d.get("guest", d.get("guest_name", d.get("name")))
            if isinstance(g, dict):
                g = g.get("name") or g.get("full_name") or ""
            put("guest", str(g or ""))
        if "room_type" in d or "type" in d:
            put("room_type", norm_type(d.get("room_type", d.get("type"))) or self.room_type)
        if "children" in d:
            try:
                put("children", int(d.get("children") or 0))
            except (TypeError, ValueError):
                pass
        if "step_free" in d:
            put("step_free", as_bool(d.get("step_free")))
        if "nights" in d:
            try:
                put("nights", int(d.get("nights") or 1))
            except (TypeError, ValueError):
                pass
        if "status" in d:
            new = norm_status(d.get("status"))
            final = ("cancelled", "checked_out", "gone")
            if not only_missing:
                if not (self.status in final and new not in final):
                    put("status", new)
            elif new in final and self.status not in final:
                # A cancellation in the report is always news worth taking.
                self.status = new
                changed.add("status")
            elif "status" not in self.known:
                put("status", new)
        if "room" in d:
            put("reported_room", key_of(d.get("room")))
        if "comment" in d or "comments" in d or "notes" in d:
            put("comment", str(d.get("comment", d.get("comments", d.get("notes"))) or ""))
        for k in ("arrival_time", "arrival", "expected_arrival", "eta"):
            if k in d:
                put("arrival", parse_time(d.get(k), ref_date))
                break
        for k in ("checkout_due", "checkout_time", "departure_time", "checkout"):
            if k in d:
                put("checkout_due", parse_time(d.get(k), ref_date))
                break
        return changed

    # -- derived
    @property
    def active(self) -> bool:
        return self.status not in ("cancelled", "checked_out", "gone")

    @property
    def details_known(self) -> bool:
        """False for a booking we only know by number (from an event), not its room type."""
        return "room_type" in self.known or "room_type" in self.override

    @property
    def needed_type(self) -> str:
        return norm_type(self.override.get("room_type")) or self.room_type or "single"

    @property
    def is_step_free(self) -> bool:
        if "step_free" in self.override:
            return bool(self.override["step_free"])
        return self.step_free

    @property
    def constraints(self) -> dict:
        return merge_constraints(self.comment_rules if self.comment_llm is None else None,
                                 self.comment_llm, self.message_constraints, self.override.get("constraints"))

    @property
    def needs_floor1(self) -> bool:
        return self.is_step_free or self.constraints["needs_floor1"]

    @property
    def waiting(self) -> bool:
        """Guest is at the desk without a room."""
        return self.active and self.arrived_today and self.in_room is None

    def label(self) -> str:
        return f"{self.id}" + (f" ({self.guest})" if self.guest else "")

    def __repr__(self) -> str:
        return (f"Booking({self.id} {self.guest} {self.needed_type} sf={self.is_step_free} st={self.status} "
                f"arr={fmt(self.arrival)} in={self.in_room} posted={self.posted_room})")
