"""Room planning: which booking gets which room.

All waiting guests, guests who must move, and today's expected arrivals are
matched to rooms in one go with the Hungarian algorithm (minimum total
cost). Hard rules make a pair impossible; soft wishes add cost. Keeping a
room we already gave someone is rewarded, so the plan stays stable.
"""
from typing import Dict, List, Optional

from .model import Booking, Room, rank, DAY_END

IMPOSSIBLE = 1_000_000.0


def hungarian(cost: List[List[float]]) -> List[int]:
    """Minimum-cost assignment. Rows <= columns. Returns column per row."""
    n = len(cost)
    if n == 0:
        return []
    m = len(cost[0])
    INF = float("inf")
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = INF
            j1 = 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    ans = [-1] * n
    for j in range(1, m + 1):
        if p[j]:
            ans[p[j] - 1] = j - 1
    return ans


class Planner:
    def __init__(self, agent):
        self.a = agent  # gives access to rooms, bookings, closures, now

    def urgency(self, b: Booking) -> float:
        now = self.a.now or 0
        if b.waiting or b.id in self.a.movers:
            return 5000.0
        if b.early:
            return 2500.0
        arr = b.arrival if b.arrival is not None else now + 120
        return max(0.0, 2000.0 - max(0, arr - now))

    def available_from(self, room: Room, b: Booking) -> Optional[int]:
        """When could b walk into this room? None = not today."""
        now = self.a.now or 0
        if self.a.free_for(room, b):
            return now
        occ = self.a.booking_by_occupant(room.occupied_by)
        if occ is None or occ.id == b.id:
            return None
        if occ.id in self.a.movers:
            return None  # will be free after the move; plan it next round
        if occ.arrived_today or occ.checkout_due is None:
            return None
        if occ.checkout_due > DAY_END:
            return None
        return max(now, occ.checkout_due)

    def pair_cost(self, b: Booking, room: Room) -> float:
        a = self.a
        now = a.now or 0
        if b.id in a.pinned:
            return -100000.0 if a.pinned[b.id] == room.key else IMPOSSIBLE
        if a.is_closed(room.key):
            return IMPOSSIBLE
        if room.key in b.rejected_rooms:
            return IMPOSSIBLE   # the hotel already refused this room for this guest
        if not b.details_known and b.rejected_rooms:
            # Learn from refusals: a refused floor-1 room was too small; a refused
            # family room (the biggest) above floor 1 means the guest needs floor 1.
            for rk in b.rejected_rooms:
                rr = a.rooms.get(rk)
                if rr is None:
                    continue
                if rr.floor == 1 and rank(room.type) <= rank(rr.type):
                    return IMPOSSIBLE
                if rr.floor != 1 and rank(rr.type) >= 3 and room.floor != 1:
                    return IMPOSSIBLE
        if rank(room.type) < rank(b.needed_type):
            return IMPOSSIBLE
        if b.is_step_free and room.floor != 1:
            return IMPOSSIBLE
        mover = b.id in a.movers
        urgent_now = b.waiting or (mover and a.mover_is_urgent(b.id))
        free = a.free_for(room, b)
        if mover and (room.key == b.in_room or not free or a.move_reason(b, room) is not None):
            return IMPOSSIBLE   # only move someone to a room that actually fixes the problem
        avail = self.available_from(room, b)
        if avail is None:
            return IMPOSSIBLE
        if urgent_now and not free:
            return IMPOSSIBLE

        cons = b.constraints
        if not b.details_known:
            # We don't know what they booked: the room least likely to be refused
            # is the biggest one, on floor 1 (no stairs).
            c = (3 - rank(room.type)) * 250.0 + (0 if room.floor == 1 else 200)
        else:
            c = (rank(room.type) - rank(b.needed_type)) * 30.0      # don't waste big rooms
        if cons["min_type"] and rank(room.type) < rank(cons["min_type"]):
            c += 400
        if cons["needs_floor1"] and room.floor != 1:
            c += 500
        if b.details_known and not b.needs_floor1 and room.floor == 1:
            c += 35                                                # keep floor 1 for those who need it
        if cons["preferred_floors"] and room.floor not in cons["preferred_floors"]:
            c += 250
        if room.floor in cons["avoid_floors"]:
            c += 250
        if cons["preferred_rooms"] and room.key not in cons["preferred_rooms"]:
            c += 120
        if room.key in cons["avoid_rooms"]:
            c += 300
        if cons["prefer_high"]:
            c += (4 - room.floor) * 45
        if cons["prefer_low"]:
            c += (room.floor - 1) * 45
        if cons["same_floor_as"]:
            other = a.find_booking(cons["same_floor_as"])
            other_room = a.rooms.get(other.in_room or other.posted_room or other.planned_room or "") if other else None
            if other_room and other_room.floor != room.floor:
                c += 150

        # Timing: is the room ready when the guest arrives?
        arrival = b.arrival if b.arrival is not None else now + 60
        if b.early or urgent_now:
            arrival = now
        if not free:
            gap = arrival - avail
            if arrival <= now + 30:
                c += 600                    # guest is about to arrive: cannot wait for a check-out
            elif gap < 45:
                c += 150
            else:
                c += 20
        if not room.clean or room.cleaner_inside:
            c += 300 if urgent_now else (60 if arrival - now < 45 else 8)
        # Stability: a small bonus for keeping the current plan, so equal options
        # don't flip-flop, but never strong enough to beat a guest's wish.
        if b.posted_room == room.key:
            c -= 60 if urgent_now else 20
        elif b.planned_room == room.key:
            c -= 5
        return c

    def plan(self, bookings: List[Booking]) -> Dict[str, Optional[str]]:
        rooms = [r for r in self.a.rooms.values()]
        if not bookings or not rooms:
            return {}
        n, m = len(bookings), len(rooms)
        matrix = []
        for b in bookings:
            row = [self.pair_cost(b, r) for r in rooms]
            skip = 20000.0 + self.urgency(b) * 3      # cost of leaving this booking without a room
            row += [skip] * n
            matrix.append(row)
        cols = hungarian(matrix)
        out: Dict[str, Optional[str]] = {}
        for i, (b, j) in enumerate(zip(bookings, cols)):
            if 0 <= j < m and matrix[i][j] < IMPOSSIBLE / 2:
                out[b.id] = rooms[j].key
            else:
                out[b.id] = None
        return out
