#!/usr/bin/env python3
"""A fake hotel API for practising offline. It copies the real rules as
described in the task, plus a burst-pipe notice in the middle of the day.

    python simulator.py --speed 6            # 6 hotel minutes per real second
    (then, in another terminal)
    HOTEL_BASE_URL=http://127.0.0.1:8765/api/hotel/v1 HOTEL_API_KEY=test python hotel_agent.py --fresh

--variant b serves the same day in a different JSON shape (bare lists, ISO
times, guest names instead of booking ids) to prove the agent is tolerant.
"""
import argparse
import json
import random
import threading
import time
from collections import Counter, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

RANK = {"single": 1, "double": 2, "family": 3}


def rtype(n):
    return {1: "single", 2: "single", 3: "double", 4: "double", 5: "family"}[n % 10]


def hhmm(m):
    m = int(m)
    return f"{m // 60 % 24:02d}:{m % 60:02d}"


class Sim:
    def __init__(self, speed, seed, variant, fail_rate):
        self.speed = speed
        self.variant = variant
        self.fail_rate = fail_rate
        self.rng = random.Random(seed)
        self.lock = threading.RLock()
        self.t0 = time.monotonic()
        self.clock = 360.0
        self.done_until = 360
        self.rooms, self.bookings, self.events, self.messages = {}, {}, [], {}
        self.timeline = []
        self.cleaners = {}      # room -> end minute
        self.repair = None      # (room, end)
        self.reqs = deque()
        self.s = Counter()
        self.notes = []
        self.report = []
        self.report_hour = -1
        self.notice_at, self.notice_deadline, self.closed_floor = 780, 870, None
        self.setup()

    # --------------------------------------------------------------- scenario
    def setup(self):
        for f in range(1, 5):
            for n in range(1, 6):
                num = f * 100 + n
                self.rooms[num] = {"floor": f, "type": rtype(num), "occ": None, "clean": True,
                                   "cleaner": False, "dirty_at": None}
        for num in (104, 202, 301):
            self.rooms[num]["clean"] = False
            self.rooms[num]["dirty_at"] = 360
        staying = [  # id, guest, room, type, checkout (min) or None=overnight, step_free
            ("S1", "Anna Rossi", 103, "double", 480, False), ("S2", "Ben Ode", 201, "single", 540, False),
            ("S3", "Chen Li", 204, "double", 600, False), ("S4", "Dia Ka", 302, "single", 630, False),
            ("S5", "Eva Berg", 305, "family", 660, False), ("S6", "Femi A", 401, "single", 570, False),
            ("S7", "Gus Hall", 404, "double", 690, False), ("S8", "Hana Sato", 405, "family", 720, False),
            ("S9", "Ivo Petrov", 203, "double", 720, False), ("S10", "Jo Kim", 303, "double", None, False),
            ("S11", "Kai Brandt", 403, "double", None, True), ("S12", "Lia Moro", 102, "single", 600, False),
        ]
        for bid, g, room, t, co, sf in staying:
            self.bookings[bid] = {"booking_id": bid, "guest": g, "room_type": t, "children": 0, "step_free": sf,
                                  "nights": 2, "status": "checked_in", "room": room, "comment": "",
                                  "checkout_due": co if co else 1440 + 660, "_arr": None}
            self.rooms[room]["occ"] = bid
            if co:
                self.timeline.append((co + self.rng.randint(-10, 15), "checkout", bid))
        arrivals = [  # id, guest, type, arrival, step_free, children, comment, truth(room)->bool
            ("A1", "Mia Grant", "single", 540, False, 0, "", None),
            ("A2", "Noah Park", "double", 570, True, 0, "", None),
            ("A3", "Olga Ivanova", "family", 600, False, 3, "We have three kids", None),
            ("A4", "Pablo Ruiz", "double", 660, False, 0, "High floor please, we love the view",
             lambda r: r // 100 == 4),
            ("A5", "Quinn Doyle", "single", 690, False, 0, "I can't use stairs, sorry!", lambda r: r // 100 == 1),
            ("A6", "Rosa Diaz", "single", 720, False, 0,
             "My sister is joining me now, so we need a bigger bed than I booked.", lambda r: RANK[rtype(r)] >= 2),
            ("A7", "Sam Okoro", "single", 780, False, 0, "Celebrating our anniversary, champagne please!", None),
            ("A8", "Tara Singh", "double", 840, False, 0, "Afraid of heights - low floor please",
             lambda r: r // 100 <= 2),
            ("A9", "Uma Patel", "single", 900, False, 0, "", None),
            ("A10", "Victor Hugo", "double", 930, False, 2, "Can we have extra beds for the two kids?",
             lambda r: r % 10 == 5),
            ("A11", "Wen Zhao", "single", 960, True, 0, "", None),
            ("A12", "Xavi Mas", "double", 1020, False, 0, "", None),
        ]
        self.truth = {}
        for bid, g, t, arr, sf, ch, com, truth in arrivals:
            self.add_booking(bid, g, t, arr, sf, ch, com, quiet=True)
            if truth:
                self.truth[bid] = truth
        # Like the real hotel: a guest who cannot use stairs is refused a room above floor 1,
        # whether the booking says step-free or only the comment does.
        self.bookings["A5"]["_floor1"] = True
        self.timeline += [
            (630, "create", ("N1", "Zoe Adams", "single", 990, False, 0, "Quiet room if possible")),
            (660, "cancel", "A12"),
            (690, "cancel", "A7"),
            (735, "change", ("A9", {"room_type": "double"})),
            (800, "create", ("N2", "Ali Khan", "single", 1050, False, 0, "Top floor please, I love a view")),
        ]
        msgs = [  # time, booking, text, topics, needs_repair
            (510, "S9", "The shower is not working and there is no hot water", ["room_problem"], True),
            (555, "A4", "Our train is delayed, we'll arrive around 12:30", ["late_arrival"], False),
            (600, "S10", "Can you recommend a good restaurant nearby?", ["question"], False),
            (680, "S11", "Water is leaking from the ceiling and I slipped on the wet floor", ["room_problem", "safety"], True),
            (565, "S12", "The party next door kept us awake all night. I want my money back.", ["noise", "refund"], False),
            (810, "S2", "I think I left my laptop charger in my room this morning", ["lost_property"], False),
            (870, "A1", "The TV remote doesn't work", ["room_problem"], True),
            (905, "A9", "Could we check in early, around 13:00? Also is there parking?", ["early_checkin", "question"], False),
            (1020, "A6", "Sparks came out of the socket when I plugged in my phone!", ["room_problem", "safety"], True),
            (1140, "S10", "What time is breakfast tomorrow?", ["question"], False),
            # Harder ones, as seen on a real practice day
            (600, "S11", "La ducha no funciona, sale muy poca agua. ¿Pueden venir a arreglarla?", ["room_problem"], True),
            (700, "S10", "There is a burning smell coming from the power socket by my bed.",
             ["room_problem", "safety"], True),
            (840, "A3", "I think I left my black jacket in the breakfast area, has anyone handed it in?",
             ["lost_property"], False),
        ]
        for i, (t, bid, text, topics, rep) in enumerate(msgs, 1):
            self.timeline.append((t, "message", (f"M{i}", bid, text, topics, rep)))
        self.timeline.append((self.notice_at, "notice", None))
        self.timeline.sort(key=lambda x: x[0])
        self.report = [self.fmt_booking(b) for b in self.bookings.values()]

    def add_booking(self, bid, g, t, arr, sf, ch, com, quiet=False):
        self.bookings[bid] = {"booking_id": bid, "guest": g, "room_type": t, "children": ch, "step_free": sf,
                              "nights": 1, "status": "booked", "room": None, "comment": com, "arrival_time": arr,
                              "_arr": arr + self.rng.randint(-15, 25), "_wait": None}
        self.timeline.append((self.bookings[bid]["_arr"], "arrive", bid))
        self.timeline.sort(key=lambda x: x[0])
        if not quiet:
            self.emit("booking.created", self.fmt_booking(self.bookings[bid]))

    # ------------------------------------------------------------------ time
    def now(self):
        return min(1320.0, 360.0 + (time.monotonic() - self.t0) * self.speed)

    def emit(self, etype, data):
        self.events.append({"event_id": len(self.events) + 1, "type": etype, "occurred_at": self.ts(self.clock),
                            "data": data})

    def ts(self, m):
        return f"2026-12-18T{hhmm(m)}:00" if self.variant == "b" else hhmm(m)

    def advance(self):
        target = int(self.now())
        while self.done_until < target:
            self.done_until += 1
            self.clock = self.done_until
            self.minute(self.done_until)

    def minute(self, t):
        for room, end in list(self.cleaners.items()):
            if t >= end:
                del self.cleaners[room]
                r = self.rooms[room]
                r["clean"], r["cleaner"] = True, False
                if r["dirty_at"] is not None and t - r["dirty_at"] > 240:
                    self.s["clean_late"] += 1
                r["dirty_at"] = None
                self.emit("cleaning.finished", {"room": self.rid(room)})
        if self.repair and t >= self.repair[1]:
            self.emit("repair.finished", {"room": self.rid(self.repair[0])})
            self.repair = None
        while self.timeline and self.timeline[0][0] <= t:
            _, kind, p = self.timeline.pop(0)
            getattr(self, "on_" + kind)(p, t)
        for b in self.bookings.values():
            if b["status"] == "waiting":
                self.try_checkin(b, t)
                if b["status"] == "waiting" and t - b["_wait"] >= 30:
                    b["status"] = "left"
                    self.s["guests_left"] += 1
                    self.notes.append(f"{hhmm(t)} {b['booking_id']} left after 30 min without a room")
        if t == self.notice_deadline:
            bad = [n for n in self.rooms if n // 100 == 2 and self.rooms[n]["occ"]]
            self.s["notice_ok" if not bad else "notice_failed"] += 1
            if bad:
                self.notes.append(f"Notice deadline missed: guests still in {bad}")
        if t % 60 == 0:
            self.report = [self.fmt_booking(b) for b in self.bookings.values()]

    def on_checkout(self, bid, t):
        b = self.bookings[bid]
        if b["status"] != "checked_in":
            return
        room = b["room"]
        b["status"] = "checked_out"
        self.rooms[room].update(occ=None, clean=False, dirty_at=t)
        self.emit("guest.checked_out", {"booking_id": bid, "room": self.rid(room)})

    def on_arrive(self, bid, t):
        b = self.bookings[bid]
        if b["status"] != "booked":
            return
        b["status"], b["_wait"] = "waiting", t
        self.emit("guest.arrived", {"booking_id": bid})
        self.try_checkin(b, t)

    def try_checkin(self, b, t):
        room = b["room"]
        if room is None:
            return
        r = self.rooms[room]
        if r["occ"] is None and r["clean"] and not r["cleaner"]:
            if ARGS.strict:
                # The real hotel refuses an unsuitable room: the guest just keeps waiting.
                why = ("the room was too small" if RANK[r["type"]] < RANK[b["room_type"]] else
                       "the guest cannot use stairs and the room was not on floor 1"
                       if (b["step_free"] or b.get("_floor1")) and r["floor"] != 1 else None)
                if why:
                    if b.get("_refused") != room:
                        b["_refused"] = room
                        self.s["refused_rooms"] += 1
                        self.notes.append(f"{hhmm(t)} {b['booking_id']} was sent to room {room}, but {why}")
                    return
            r["occ"] = b["booking_id"]
            b["status"] = "checked_in"
            waited = t - b["_wait"]
            self.s["checked_in"] += 1
            self.s["wait_total"] += waited
            ok = RANK[r["type"]] >= RANK[b["room_type"]] and (not b["step_free"] or r["floor"] == 1) \
                and r["floor"] != self.closed_floor
            self.s["suitable" if ok else "unsuitable"] += 1
            if not ok:
                self.notes.append(f"{b['booking_id']} got unsuitable room {room}")
            if b["booking_id"] in self.truth:
                good = self.truth[b["booking_id"]](room)
                self.s["comment_ok" if good else "comment_missed"] += 1
                if not good:
                    self.notes.append(f"{b['booking_id']} comment not followed (room {room}): {b['comment']}")

    def on_create(self, p, t):
        self.add_booking(*p)

    def on_cancel(self, bid, t):
        self.bookings[bid]["status"] = "cancelled"
        self.emit("booking.cancelled", {"booking_id": bid})

    def on_change(self, p, t):
        bid, ch = p
        self.bookings[bid].update(ch)
        self.emit("booking.changed", {"booking_id": bid, "changes": ch})

    def on_message(self, p, t):
        mid, bid, text, topics, rep = p
        self.messages[mid] = {"at": t, "bid": bid, "topics": topics, "repair": rep, "replied": None}
        self.emit("message.received", {"message_id": mid, "booking_id": bid, "text": text})

    def on_notice(self, p, t):
        self.closed_floor = 2
        self.emit("notice", {"text": "A pipe has burst above floor 2. Move every guest on floor 2 to another "
                                     f"floor by {hhmm(self.notice_deadline)} and do not put anyone on floor 2 "
                                     "for the rest of the day."})

    # ------------------------------------------------------------- formats
    def rid(self, num):
        return str(num) if self.variant == "b" else num

    def fmt_room(self, num):
        r = self.rooms[num]
        occ = r["occ"]
        if occ is None and self.variant == "c":   # reservations shown as occupied_by
            occ = next((bid for bid, b in self.bookings.items()
                        if b.get("room") == num and b["status"] in ("booked", "waiting")), None)
        if occ and self.variant == "b":
            occ = self.bookings[occ]["guest"]
        return {"room": self.rid(num), "floor": r["floor"], "type": r["type"], "occupied_by": occ,
                "clean": r["clean"], "cleaner_inside": r["cleaner"]}

    def fmt_booking(self, b):
        d = {k: v for k, v in b.items() if not k.startswith("_")}
        if d.get("room") is not None:
            d["room"] = self.rid(d["room"])
        for k in ("arrival_time", "checkout_due"):
            if d.get(k) is not None:
                v = d[k]
                d[k] = (f"2026-12-{18 + v // 1440}T{hhmm(v)}:00" if self.variant == "b" else hhmm(v))
        if b["status"] in ("checked_in",):
            d.pop("arrival_time", None)
        return d

    def wrap(self, key, items, extra=None):
        if self.variant == "b" and key != "events":
            return items
        out = {key: items, "hotel_time": self.ts(self.clock)}
        out.update(extra or {})
        return out

    # ------------------------------------------------------------- handlers
    def handle(self, method, path, query, body):
        with self.lock:
            nowr = time.monotonic()
            while self.reqs and nowr - self.reqs[0] > 1.0:
                self.reqs.popleft()
            self.reqs.append(nowr)
            if len(self.reqs) > 5:
                self.s["rate_limited"] += 1
                return 429, {"error": "Too many requests. Max 5 per second."}
            if self.rng.random() < self.fail_rate:
                return 503, {"error": "The old system is busy, try again."}
            self.advance()
            finished = self.now() >= 1320
            if path == "/status":
                st = {"finished": finished, "hotel_time": self.ts(self.clock)}
                if self.variant == "b":
                    st = {"status": "finished" if finished else "running", "hotel_time": self.ts(self.clock)}
                if finished:
                    st["score"] = self.scorecard()
                return 200, st
            if finished and method == "POST":
                return 409, {"error": "The day has finished."}
            if path == "/rooms":
                return 200, self.wrap("rooms", [self.fmt_room(n) for n in sorted(self.rooms)])
            if path == "/bookings":
                # Oldest bookings first (guests already staying, then arrivals, then today's new ones)
                items = sorted(self.report, key=lambda d: ("SAN".index(str(d["booking_id"])[0]),
                                                          int(str(d["booking_id"])[1:])))
                ps = ARGS.page_size
                if not ps:
                    return 200, self.wrap("bookings", items)
                pages = max(1, -(-len(items) // ps))
                if ARGS.paging == "stuck":                  # only ever the first page
                    return 200, self.wrap("bookings", items[:ps])
                if ARGS.paging == "cursor":
                    start = int(query.get("cursor", ["0"])[0] or 0)
                    nxt = str(start + ps) if start + ps < len(items) else None
                    return 200, self.wrap("bookings", items[start:start + ps], {"next": nxt})
                if ARGS.paging == "hidden0":               # pages count from 0, nothing says so
                    page0 = max(0, int(query.get("page", ["0"])[0] or 0))
                    return 200, self.wrap("bookings", items[page0 * ps: (page0 + 1) * ps])
                page = max(1, int(query.get("page", ["1"])[0] or 1))
                chunk = items[(page - 1) * ps: page * ps]
                if ARGS.paging == "page":
                    return 200, self.wrap("bookings", chunk, {"page": page, "total_pages": pages,
                                                              "total": len(items)})
                return 200, self.wrap("bookings", chunk)     # "hidden": pages exist, the answer doesn't say so
            if path.startswith("/bookings/"):
                if not ARGS.booking_lookup:
                    return 404, {"error": "Not found"}
                b = self.bookings.get(path.split("/")[2])
                if not b:
                    return 404, {"error": "unknown booking"}
                return 200, {"booking": self.fmt_booking(b), "hotel_time": self.ts(self.clock)}
            if path == "/events":
                after = int(float(query.get("after", ["0"])[0] or 0))
                evs = [e for e in self.events if e["event_id"] > after][:50]
                nxt = evs[-1]["event_id"] if evs else after
                return 200, {"events": evs, "next": nxt, "hotel_time": self.ts(self.clock)}
            if method != "POST":
                return 404, {"error": "not found"}
            t = self.clock
            if path == "/assign":
                bid, room = str(body.get("booking_id")), int(str(body.get("room")))
                b = self.bookings.get(bid)
                if not b or room not in self.rooms:
                    return 400, {"error": "unknown booking or room"}
                if b["status"] == "checked_in":
                    old = b["room"]
                    if old != room:
                        self.s["moves"] += 1
                        good = (old // 100 == self.closed_floor) or (b["step_free"] and old // 100 != 1)
                        if not good:
                            self.s["bad_moves"] += 1
                            self.notes.append(f"{hhmm(t)} moved {bid} {old}->{room} without clear reason")
                        self.rooms[old].update(occ=None, clean=False, dirty_at=t)
                        self.rooms[room]["occ"] = bid
                b["room"] = room
                if b["status"] == "waiting":
                    self.try_checkin(b, t)
                if self.closed_floor and room // 100 == self.closed_floor:
                    self.s["assigned_closed_floor"] += 1
                return 200, {"ok": True, "hotel_time": self.ts(t)}
            if path == "/clean":
                room = int(str(body.get("room")))
                r = self.rooms[room]
                if r["occ"]:
                    self.s["cleaner_into_occupied"] += 1
                    return 409, {"error": "A guest is staying in this room."}
                if len(self.cleaners) >= 2:
                    return 409, {"error": "No cleaner is free right now."}
                if r["cleaner"]:
                    return 409, {"error": "A cleaner is already inside."}
                r["cleaner"] = True
                self.cleaners[room] = t + 30
                return 200, {"ok": True, "hotel_time": self.ts(t)}
            if path == "/repair":
                room = int(str(body.get("room")))
                if self.repair:
                    return 409, {"error": "The repair person is busy."}
                self.repair = (room, t + 45)
                for m in self.messages.values():
                    if m["repair"] and m.get("repair_at") is None and self.bookings[m["bid"]].get("room") == room:
                        m["repair_at"] = t
                return 200, {"ok": True, "hotel_time": self.ts(t)}
            if path == "/reply":
                mid = str(body.get("message_id"))
                m = self.messages.get(mid)
                if not m:
                    return 404, {"error": "unknown message"}
                if m["replied"] is not None:
                    return 409, {"error": "You already replied to this message."}
                m["replied"] = t
                m["got_topics"] = sorted(body.get("topics") or [])
                m["got_escalate"] = bool(body.get("escalate"))
                m["text"] = body.get("text", "")
                return 200, {"ok": True, "hotel_time": self.ts(t)}
            return 404, {"error": "not found"}

    def scorecard(self):
        msg_ok = 0
        details = []
        for mid, m in sorted(self.messages.items(), key=lambda x: int(x[0][1:])):
            limit = 30 if "safety" in m["topics"] else 120
            on_time = m["replied"] is not None and m["replied"] - m["at"] <= limit
            topics_ok = m.get("got_topics") == sorted(m["topics"])
            esc_ok = m.get("got_escalate") == ("refund" in m["topics"] or "safety" in m["topics"])
            rep_ok = (not m["repair"]) or (m.get("repair_at") is not None and m["repair_at"] - m["at"] <= 120)
            ok = on_time and topics_ok and esc_ok and rep_ok
            msg_ok += ok
            details.append(f"{mid}: {'OK' if ok else 'X'} time={on_time} topics={topics_ok}"
                           f"({m.get('got_topics')} vs {sorted(m['topics'])}) escalate={esc_ok} repair={rep_ok}")
        dirty_now = [n for n, r in self.rooms.items() if not r["clean"] and r["dirty_at"] is not None
                     and self.clock - r["dirty_at"] > 240]
        return {"counts": dict(self.s), "messages_ok": f"{msg_ok}/{len(self.messages)}", "message_details": details,
                "rooms_dirty_over_4h_at_end": dirty_now, "notes": self.notes}


SIM = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _go(self, method):
        if self.headers.get("Authorization", "") != f"Bearer {ARGS.key}":
            return self._send(401, {"error": "Your key is missing or wrong."})
        u = urlparse(self.path)
        path = u.path.replace("/api/hotel/v1", "", 1)
        body = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad json"})
        if SIM.rng.random() < SIM.fail_rate / 3:
            time.sleep(0.6)
        code, payload = SIM.handle(method, path, parse_qs(u.query), body)
        self._send(code, payload)

    def _send(self, code, payload):
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--speed", type=float, default=1.33, help="hotel minutes per real second (practice day = 1.33)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--variant", choices=["a", "b", "c"], default="a")
    ap.add_argument("--fail-rate", type=float, default=0.04)
    ap.add_argument("--key", default="test")
    ap.add_argument("--page-size", type=int, default=8,
                    help="bookings per page of GET /bookings, sorted by id like the real hotel (0 = one page)")
    ap.add_argument("--paging", choices=["page", "cursor", "hidden", "hidden0", "stuck"], default="hidden",
                    help="how pages show: page/total_pages fields, a 'next' cursor, not at all (?page=N still "
                         "works), or stuck (only page 1 can ever be read)")
    ap.add_argument("--no-booking-lookup", dest="booking_lookup", action="store_false",
                    help="GET /bookings/<id> answers 404")
    ap.add_argument("--lenient", dest="strict", action="store_false",
                    help="check guests into unsuitable rooms (old behaviour) instead of refusing like the real hotel")
    ARGS = ap.parse_args()
    SIM = Sim(ARGS.speed, ARGS.seed, ARGS.variant, ARGS.fail_rate)
    print(f"Fake hotel on http://127.0.0.1:{ARGS.port}/api/hotel/v1  (key: {ARGS.key}, "
          f"day lasts {960 / ARGS.speed:.0f}s)")
    srv = ThreadingHTTPServer(("127.0.0.1", ARGS.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
