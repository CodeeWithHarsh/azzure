# Hotel Agent: a program that runs a small hotel by itself

A Python program that runs a 20-room hotel for a whole day through the hotel system's API, with nobody at the desk. It gives every arriving guest a suitable room, follows what guests write in their booking comments, keeps rooms clean, answers guest messages (escalating refunds and safety issues to a manager), sends the repair person, and reacts to an unexpected management notice in the middle of the day.

It needs **no installs** (pure Python standard library). It runs on rules alone and gets smarter with an optional AI key (Claude, OpenAI-compatible or Gemini).

## The business problem

Small hotels run on thin staff. The front desk juggles check-ins, housekeeping, maintenance and guest messages all at once, and the costly mistakes are the easy-to-miss ones:

* a guest in a wheelchair given a 3rd-floor room,
* a guest waiting in the lobby because their room is still dirty,
* a safety complaint ("sparks from the socket") answered hours later,
* a receptionist promising a refund nobody approved.

This program does the routine work automatically and consistently. It also escalates the cases that need a human (money, safety), and it lets a manager step in at any moment.

## How it works

```mermaid
flowchart LR
    API[(Hotel API)] -->|events, rooms, bookings| LOOP
    subgraph LOOP[Control loop, every second]
      E[Read new events] --> S[Refresh room states]
      S --> M[Answer messages]
      M --> V[Moves needed?]
      V --> P[Plan rooms<br/>Hungarian algorithm]
      P --> C[Send cleaners]
      C --> R[Send repair person]
    end
    LOOP -->|assign / clean / repair / reply| API
    B[Language brain<br/>rules + optional AI] <--> LOOP
    H[You: hotelctl.py] -->|commands.jsonl| LOOP
    LOOP <--> ST[(state.json<br/>safe restart)]
```

The program works like a thermostat: once a second it compares how the hotel *should* be with how it *is*, then makes the smallest change that closes the gap. If an API call fails, it simply tries again on the next round. That makes it robust against the "old system" (slow answers, random errors, rate limits).

### 1. Rooms for arriving guests (30 pts)
* All waiting guests, guests who must move, and today's expected arrivals are matched to rooms in one go with the **Hungarian algorithm** (minimum-cost assignment). This avoids the trap of greedily giving the last floor-1 room to someone who doesn't need it.
* **Hard rules** make a room impossible: too small, step-free guest not on floor 1, room closed, room occupied by someone staying the night.
* **Soft costs**: wasting a bigger room, using a floor-1 room for someone who doesn't need it, going against a comment, a room that won't be free or clean in time.
* A room is reserved (`POST /assign`) only once it is **free and clean**, up to 2 hotel hours before arrival. Dirty rooms that are planned for a guest get cleaned first.
* If a guest is waiting, they get the first ready room within a second and their room jumps to the front of the cleaning queue. The log warns at 10 minutes.
* **Every booking is read, page by page.** The hotel's booking list comes in pages (a real practice day showed only 8 bookings on the first page). The program follows whatever paging the answer shows (`next` links or cursors, `page`/`total_pages`, `has_more`, `offset`). If the answer shows none, it tries the common styles once and remembers the one that works. The first page's raw answer is saved to `probe/bookings_live.json`.
* **No guessed rooms.** A guest known only by booking number (from an event) is looked up first, by re-reading the list and asking `GET /bookings/<id>`. Only if that fails do they get the safest room (biggest, floor 1).
* **Refused rooms are noticed.** The hotel accepts `POST /assign` even for an unsuitable room, and the guest just keeps waiting. If a guest is still not in a ready room a few minutes after it was given, the program treats the room as refused and picks another. After 30 minutes without a room a guest leaves (the hotel sends no event for this), so the program stops holding rooms for them.

### 2. Following guest comments (15 pts)
Each comment is read by rules immediately and by the AI (if configured) a moment later. Typical outcomes: wheelchair/crutches/"can't do stairs" → floor 1; "three kids"/"extra beds" → family room; "high floor"/"afraid of heights" → floor preference; "celebrating our anniversary" → no effect on the room. Comments that don't affect the room are ignored, so nobody gets moved or upgraded for no reason.

### 3. Cleaning (10 pts)
2 cleaners, 30 minutes per room, within 4 hours of a check-out. Priority: rooms needed by a waiting guest → rooms for arrivals in the next 2 hours → oldest dirty room. A cleaner is **never** sent into a room where a guest is staying.

### 4. Guest messages and repairs (20 pts)
* Every message is classified into **all** applicable topics: `room_problem, noise, late_arrival, early_checkin, refund, lost_property, safety, question`.
* `escalate` is set from the topics: **true exactly when the guest wants money back or someone could get hurt**.
* Replies go out within seconds (deadline: 2 hours, or 30 minutes for safety). If the AI is slow, the program answers with rules rather than miss the deadline.
* **Never promises money.** Every AI-written reply passes a guard; anything mentioning refunds, discounts, compensation and so on is replaced by a safe template ("I've passed your request to our manager").
* Broken things trigger the repair person (1 person, 45 minutes per job, safety first, within 2 hours).
* Strong danger words (gas, sparks, smoke, a burning smell, injury...) always count as `safety`, even if the AI misses them.
* Messages in Spanish, French, German, Italian or Portuguese are understood by the rules too ("la ducha no funciona" is a room problem and the repair person is sent). The reply starts with a short line in the guest's language, followed by the English text.

### 5. The notice (25 pts)
When the `notice` event arrives, the program:
1. prints a big red banner with the text and deadline (and beeps),
2. turns the plain English into actions (AI if available, rules as backup): close rooms/floors, move guests out, change the number of cleaners, urgent cleaning or repairs, specific room assignments,
3. carries them out: guests in closed rooms are moved (a *good reason*), nobody new is put there,
4. prints exactly what it decided, so **you can correct it** with `hotelctl.py` (see below) before the deadline.

### Moving guests
Only with a good reason: room closed by the notice, a room smaller than booked, a step-free guest not on floor 1, a guest who can't use stairs, or a manual instruction. A guest is only moved into a room that actually fixes the problem, so there is no ping-pong.

## Setup (5 minutes)

1. Install Python 3.9 or newer ([python.org](https://www.python.org/downloads/); on Windows tick "Add Python to PATH").
2. Download this folder and open a terminal in it.
3. Create your settings file:
   * Windows: `copy .env.example .env`
   * Mac/Linux: `cp .env.example .env`
4. Open `.env` and put your hotel key after `HOTEL_API_KEY=`. Optionally add one AI key.
5. Check everything works: `python hotel_agent.py check` (on Windows you can also use `py` instead of `python`).

## Running a day

1. On the task page click **Start a practice day**.
2. Straight away run: `python hotel_agent.py --fresh`
3. Watch the coloured log. Green = action taken, cyan = event, magenta = AI understanding, yellow = warning, red = needs your attention.
4. When the day ends, the program prints a summary. Check your score on the task page.

`--fresh` forgets any memory from a previous day. If you stop the program mid-day (Ctrl+C) or change the code, run it again **without** `--fresh` and it resumes without replying to anything twice.

Other commands:

| Command | What it does |
|---|---|
| `python hotel_agent.py check` | Tests the hotel key and the AI key |
| `python hotel_agent.py probe` | Saves the raw API answers to `probe/` (to see the exact format) |
| `python hotel_agent.py --no-ai` | Rules only, even if an AI key is set |
| `python hotel_agent.py --dry-run` | Reads everything but changes nothing |

## Taking control by hand (second terminal)

```
python hotelctl.py status                       # room-by-room table in the program window
python hotelctl.py close --floor 2 --evacuate   # close floor 2 and move its guests out
python hotelctl.py close --room 204 --until 18:00
python hotelctl.py open --floor 2               # undo a closure
python hotelctl.py cleaners 1                   # only one cleaner left
python hotelctl.py repair-off                   # repair person unavailable (repair-on to undo)
python hotelctl.py assign B12 105               # give/move booking B12 to room 105 (and keep it there)
python hotelctl.py booking B12 --step-free yes  # correct a booking
python hotelctl.py clean 302                    # clean 302 next
python hotelctl.py reply M7 "text" --topics safety,room_problem --escalate
python hotelctl.py pause / resume               # stop/start automatic actions
python hotelctl.py show rooms                   # read the API directly
```

Commands go through the running program (via `commands.jsonl`), so its memory stays in sync with what you did.

## Practising offline

`simulator.py` is a fake hotel that follows the same rules: check-ins and check-outs, booking changes and cancellations, 10 guest messages with known correct answers, a burst-pipe notice at 13:00, rate limits and random 503 errors. At the end it prints a rough score.

```
python simulator.py --speed 6                     # terminal 1: a day takes ~3 minutes
# terminal 2 (Mac/Linux):
HOTEL_BASE_URL=http://127.0.0.1:8765/api/hotel/v1 HOTEL_API_KEY=test python hotel_agent.py --fresh
# terminal 2 (Windows PowerShell):
$env:HOTEL_BASE_URL="http://127.0.0.1:8765/api/hotel/v1"; $env:HOTEL_API_KEY="test"; python hotel_agent.py --fresh
```

`--variant b` serves the same day in a different JSON shape (bare lists, ISO times, guest names instead of booking ids). This shows that the parser is tolerant.

Like the real hotel, the simulator serves the booking list in pages (8 per page, oldest first) and refuses to check a guest into an unsuitable room. It also includes the hard cases from a real practice day: a burning smell, a Spanish message, a lost jacket "in the breakfast area", "a bigger bed than I booked" and "I can't use stairs". Options:

| Option | What it does |
|---|---|
| `--paging hidden` (default) | pages exist but the answer doesn't say so (`?page=2` works) |
| `--paging hidden0` | the same, but pages count from 0 |
| `--paging page` / `--paging cursor` | the answer has `page`/`total_pages`, or a `next` cursor |
| `--paging stuck` | only the first page can ever be read (tests the per-booking lookup) |
| `--page-size 0` | everything on one page |
| `--no-booking-lookup` | `GET /bookings/<id>` answers 404 |
| `--lenient` | checks guests into unsuitable rooms (the old, too-friendly behaviour) |

Latest simulated result, in every paging style: 12/12 guests in a suitable room with zero waiting, 5/5 comments followed, notice done before the deadline, 13/13 messages right, no room dirty for more than 4 hours, no unnecessary moves.

Unit tests: `python -m unittest discover tests`

## Tech stack and why

| Choice | Why |
|---|---|
| **Python, standard library only** | Runs anywhere with no installs, which matters for a timed run on your own laptop. It is also easy to read in a review. |
| **One control loop (reconcile pattern)** | Simple to reason about, recovers on its own from failed calls, and has no race conditions between threads that touch the hotel. |
| **Rate limiter + retries with backoff** | The API allows 5 requests a second and is "old". We use at most 4 a second (leaving room for manual calls) and retry timeouts, 429 and 5xx answers. |
| **Hungarian algorithm** for rooms | Rooms are a matching problem with competing guests. An optimal match beats first-come-first-served, especially for the 5 floor-1 rooms. |
| **Rules + optional LLM ("hybrid AI")** | The LLM understands messy language. Rules guarantee speed, work offline, and act as a safety net (danger words always escalate). The program never depends on the AI being up. |
| **LLM calls in background threads** | A slow AI answer never stops guests from being checked in. |
| **Guardrails on AI output** | Topics are checked against the allowed list, `escalate` is computed from the topics, and money promises are filtered out. The AI suggests; the code decides. |
| **state.json + commands.jsonl** | Safe restarts mid-day, plus a human-in-the-loop way to steer the program during the notice. |
| **A simulator** | Lets you test the whole day in 3 minutes, repeatably, instead of only in 12-minute practice runs. |

## Files

```
hotel_agent.py     start here: run / check / probe
hotelctl.py        manual control while it runs
simulator.py       fake hotel for offline practice
hotel/
  agent.py         the control loop: events, rooms, moves, cleaning, repairs, messages, notice
  planner.py       room matching (Hungarian algorithm + cost rules)
  brain.py         AI prompts, merging AI with rules, reply guard and templates
  rules.py         keyword rules for comments, messages, notices
  llm.py           tiny HTTP client for Anthropic / OpenAI-compatible / Gemini
  api.py           hotel API client: rate limit, retries, tolerant parsing
  model.py         rooms, bookings, times
  state.py         memory file for safe restarts
  config.py        settings from .env
tests/             unit tests
```

## Ideas for a real hotel

Connect to a real property management system, alert the manager on Slack or WhatsApp for escalations, learn cleaning times from history, forecast late check-outs, and add a small web dashboard.
