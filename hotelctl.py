#!/usr/bin/env python3
"""Steer the running program by hand (use a second terminal).

Commands are written to commands.jsonl; the running program picks them up
within a second, so its memory stays in step with what you did.

Examples
  python hotelctl.py close --floor 2 --evacuate     close floor 2 and move its guests out
  python hotelctl.py close --room 204 --until 18:00
  python hotelctl.py open --floor 2
  python hotelctl.py cleaners 1                     only one cleaner from now on
  python hotelctl.py repair-off / repair-on         repair person away / back
  python hotelctl.py assign B12 105                 give (or move) booking B12 to room 105
  python hotelctl.py unpin B12
  python hotelctl.py clean 302                      send a cleaner to 302 first
  python hotelctl.py repair 302
  python hotelctl.py booking B12 --step-free yes    correct a booking
  python hotelctl.py reply M7 "text" --topics safety,room_problem --escalate
  python hotelctl.py pause / resume                 stop / restart automatic actions
  python hotelctl.py status                         print a room-by-room table in the program window
  python hotelctl.py show rooms|bookings|status|events   read the API directly
"""
import argparse
import json
import sys
import time

from hotel.config import Config


def send(cfg: Config, cmd: dict) -> None:
    with open(cfg.commands_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(cmd) + "\n")
    print(f"sent: {json.dumps(cmd)}")


def yes(v):
    return None if v is None else v.lower() in ("yes", "y", "true", "1", "on")


def show(cfg: Config, what: str) -> None:
    from hotel.api import HotelAPI
    api = HotelAPI(cfg.base_url, cfg.api_key, 2, cfg.http_timeout)
    path = {"rooms": "/rooms", "bookings": "/bookings", "status": "/status", "events": "/events?after=0"}[what]
    data = api.request("GET", path)
    print(json.dumps(data, indent=2)[:20000])


def main() -> None:
    cfg = Config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("close", "open"):
        p = sub.add_parser(name)
        p.add_argument("--room", action="append", default=[])
        p.add_argument("--floor", action="append", type=int, default=[])
        if name == "close":
            p.add_argument("--evacuate", action="store_true", help="move current guests out")
            p.add_argument("--until", help="HH:MM when it opens again")
    p = sub.add_parser("cleaners"); p.add_argument("n", type=int)
    sub.add_parser("repair-off"); sub.add_parser("repair-on")
    p = sub.add_parser("assign"); p.add_argument("booking_id"); p.add_argument("room")
    p = sub.add_parser("unpin"); p.add_argument("booking_id")
    p = sub.add_parser("clean"); p.add_argument("room", nargs="+")
    p = sub.add_parser("repair"); p.add_argument("room", nargs="+")
    p = sub.add_parser("booking"); p.add_argument("booking_id")
    p.add_argument("--step-free"); p.add_argument("--room-type"); p.add_argument("--needs-floor1")
    p = sub.add_parser("reply"); p.add_argument("message_id"); p.add_argument("text")
    p.add_argument("--topics", default="question"); p.add_argument("--escalate", action="store_true")
    for name in ("pause", "resume", "status"):
        sub.add_parser(name)
    p = sub.add_parser("note"); p.add_argument("text")
    p = sub.add_parser("show"); p.add_argument("what", choices=["rooms", "bookings", "status", "events"])
    a = ap.parse_args()

    if a.cmd == "show":
        return show(cfg, a.what)
    c = {"cmd": a.cmd, "at": time.time()}
    if a.cmd in ("close", "open"):
        c.update(rooms=a.room, floors=a.floor)
        if a.cmd == "close":
            c.update(evacuate=a.evacuate, until=a.until)
        if not (a.room or a.floor):
            sys.exit("give --room or --floor")
    elif a.cmd == "cleaners":
        c["n"] = a.n
    elif a.cmd in ("repair-off", "repair-on"):
        c = {"cmd": "repair_available", "on": a.cmd == "repair-on"}
    elif a.cmd == "assign":
        c.update(booking_id=a.booking_id, room=a.room)
    elif a.cmd == "unpin":
        c["booking_id"] = a.booking_id
    elif a.cmd in ("clean", "repair"):
        c["rooms"] = a.room
    elif a.cmd == "booking":
        c.update(booking_id=a.booking_id, step_free=yes(a.step_free), room_type=a.room_type,
                 needs_floor1=yes(a.needs_floor1))
    elif a.cmd == "reply":
        c.update(message_id=a.message_id, text=a.text,
                 topics=[t.strip() for t in a.topics.split(",") if t.strip()], escalate=a.escalate)
    elif a.cmd == "note":
        c["text"] = a.text
    send(cfg, c)


if __name__ == "__main__":
    main()
