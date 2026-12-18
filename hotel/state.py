"""Small JSON file that lets the program be stopped and restarted mid-day
without replying twice or forgetting what the notice said."""
import json
import os
import time
from typing import Any

FRESH = {
    "fingerprint": None,
    "saved_at": 0,
    "last_hotel_min": None,
    "replied": {},          # message_id -> {topics, escalate, text}
    "posted": {},           # booking_id -> room we assigned
    "pinned": {},           # booking_id -> room fixed by hand / notice
    "closures": {},         # room -> {"until": min|None, "evacuate": bool, "reason": str}
    "cleaners_total": None,
    "repair_available": True,
    "notices": {},          # event_id -> {"text", "deadline", "actions"}
    "comment_ai": {},       # booking_id -> {"comment": str, "result": dict}
    "message_constraints": {},
    "overrides": {},        # booking_id -> dict
    "commands_offset": 0,
    "paused": False,
}


class State:
    def __init__(self, path: str):
        self.path = path
        self.data: dict = json.loads(json.dumps(FRESH))
        self.dirty = False
        self.last_save = 0.0
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    loaded = json.load(f)
                for k, v in loaded.items():
                    self.data[k] = v
            except (OSError, ValueError):
                pass

    def __getitem__(self, k: str) -> Any:
        return self.data[k]

    def __setitem__(self, k: str, v: Any) -> None:
        self.data[k] = v
        self.dirty = True

    def touch(self) -> None:
        self.dirty = True

    def age_seconds(self) -> float:
        return time.time() - float(self.data.get("saved_at") or 0)

    def reset(self, keep_commands_offset: int = 0) -> None:
        self.data = json.loads(json.dumps(FRESH))
        self.data["commands_offset"] = keep_commands_offset
        self.dirty = True

    def save(self, force: bool = False) -> None:
        if not (self.dirty or force):
            return
        if not force and time.monotonic() - self.last_save < 1.5:
            return
        self.data["saved_at"] = time.time()
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)
            self.dirty = False
            self.last_save = time.monotonic()
        except OSError:
            pass
