#!/usr/bin/env python3
"""Runs the pretend hotel by itself.

    python hotel_agent.py            run the day (waits for it to start)
    python hotel_agent.py --fresh    run, forgetting any saved memory first
    python hotel_agent.py check      test the hotel key and the AI key
    python hotel_agent.py probe      save raw API answers to probe/ for debugging
"""
import argparse
import json
import os
import sys
import threading
import time

from hotel.agent import Agent
from hotel.api import APIError, HotelAPI
from hotel.brain import Brain
from hotel.config import Config
from hotel.llm import LLM

COLORS = {"action": "\033[92m", "event": "\033[96m", "warn": "\033[93m", "alert": "\033[91;1m",
          "ai": "\033[95m", "status": "\033[94m", "info": "\033[0m"}
RESET = "\033[0m"


class Logger:
    def __init__(self, path: str):
        if os.name == "nt":
            os.system("")  # turns on colours in the Windows terminal
        try:
            # A guest message in a script the console can't show must never stop the program.
            sys.stdout.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
        self.color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        self.file = open(path, "a", encoding="utf-8")
        self.lock = threading.Lock()
        self.clock = lambda: "--:--"

    def __call__(self, msg: str, kind: str = "info") -> None:
        line = f"[{self.clock()}] {msg}"
        with self.lock:
            if self.color:
                print(f"{COLORS.get(kind, '')}{line}{RESET}", flush=True)
            else:
                print(line, flush=True)
            self.file.write(f"{time.strftime('%H:%M:%S')} {kind:<6} {line}\n")
            self.file.flush()


def build(args):
    cfg = Config()
    if not cfg.api_key:
        sys.exit("No hotel key. Copy .env.example to .env and put your key after HOTEL_API_KEY=")
    log = Logger(cfg.log_file)
    api = HotelAPI(cfg.base_url, cfg.api_key, cfg.max_rps, cfg.http_timeout, log)
    llm = LLM(cfg)
    if getattr(args, "no_ai", False):
        llm.enabled = False
    return cfg, log, api, llm


def cmd_check(args) -> None:
    cfg, log, api, llm = build(args)
    try:
        log(f"Hotel API status: {json.dumps(api.status())[:300]}", "action")
    except APIError as e:
        log(f"Hotel API problem: {e}", "alert")
    if llm.enabled:
        err = llm.ping()
        log(f"AI ({llm.describe()}): {'OK' if err is None else 'FAILED - ' + err}", "action" if err is None else "alert")
        if err:
            log("The program still works without AI (rules only). Fix LLM_MODEL / key or run with --no-ai.", "warn")
    else:
        log("AI is off: no ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY set. Rules only.", "warn")


def cmd_probe(args) -> None:
    cfg, log, api, llm = build(args)
    os.makedirs("probe", exist_ok=True)
    for name, path in (("status", "/status"), ("rooms", "/rooms"), ("bookings", "/bookings"),
                       ("events", "/events?after=0")):
        try:
            data = api.request("GET", path)
        except APIError as e:
            data = {"error": str(e)}
        with open(os.path.join("probe", f"{name}.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        shape = list(data.keys()) if isinstance(data, dict) else f"list of {len(data)}"
        log(f"{path}: saved to probe/{name}.json  (top level: {shape})", "action")
    log("Done. These files show the exact format of the API answers.", "info")


def cmd_run(args) -> None:
    cfg, log, api, llm = build(args)
    brain = Brain(llm, log)
    agent = Agent(cfg, api, brain, log, fresh=args.fresh, dry_run=args.dry_run)
    from hotel.model import fmt
    log.clock = lambda: fmt(agent.now)
    log(f"Hotel agent starting. API {cfg.base_url} | AI: {llm.describe()} | "
        f"max {cfg.max_rps} requests/s{' | DRY RUN (no changes sent)' if args.dry_run else ''}", "info")
    if llm.enabled:
        err = llm.ping()
        if err:
            log(f"AI test failed ({err}). Continuing with rules only.", "alert")
            llm.enabled = False
        else:
            log("AI test OK.", "info")
    try:
        agent.run()
    except KeyboardInterrupt:
        agent.state.save(force=True)
        log("Stopped by you (Ctrl+C). Memory saved; run again to resume.", "warn")


def main() -> None:
    ap = argparse.ArgumentParser(description="Runs the pretend hotel by itself.")
    ap.add_argument("command", nargs="?", default="run", choices=["run", "check", "probe"])
    ap.add_argument("--fresh", action="store_true", help="forget saved memory (state.json) first")
    ap.add_argument("--no-ai", action="store_true", help="use rules only, even if an AI key is set")
    ap.add_argument("--dry-run", action="store_true", help="read everything but send no changes")
    args = ap.parse_args()
    {"run": cmd_run, "check": cmd_check, "probe": cmd_probe}[args.command](args)


if __name__ == "__main__":
    main()
