"""Unit tests. Run:  python -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hotel import rules                                   # noqa: E402
from hotel.brain import Brain, safe_reply, template_reply  # noqa: E402
from hotel.model import Booking, parse_time, type_from_number, floor_from_number  # noqa: E402
from hotel.planner import hungarian                       # noqa: E402


class TestModel(unittest.TestCase):
    def test_room_numbers(self):
        self.assertEqual(floor_from_number(304), 3)
        self.assertEqual(type_from_number("402"), "single")
        self.assertEqual(type_from_number(203), "double")
        self.assertEqual(type_from_number(105), "family")

    def test_times(self):
        self.assertEqual(parse_time("09:30"), 570)
        from datetime import date
        self.assertEqual(parse_time("2026-12-19T11:00:00", date(2026, 12, 18)), 1440 + 660)

    def test_stale_report_does_not_overwrite_event(self):
        b = Booking("B1")
        b.update({"room_type": "double"})          # from an event
        b.update({"room_type": "single"}, only_missing=True)  # old report
        self.assertEqual(b.room_type, "double")


class TestRules(unittest.TestCase):
    def topics(self, text):
        return rules.analyse_message(text)["topics"]

    def test_messages(self):
        self.assertEqual(self.topics("The shower is broken and I slipped on the wet floor"), ["room_problem", "safety"])
        self.assertEqual(self.topics("Our flight is delayed, we'll arrive at 23:30"), ["late_arrival"])
        self.assertEqual(self.topics("I want a refund, the room is dirty"), ["room_problem", "refund"])
        self.assertEqual(self.topics("I left my charger in room 203"), ["lost_property"])
        self.assertEqual(self.topics("What time is breakfast?"), ["question"])
        self.assertIn("safety", self.topics("I smell gas in the corridor"))

    def test_repair_detection(self):
        self.assertTrue(rules.analyse_message("The TV remote doesn't work")["needs_repair"])
        self.assertFalse(rules.analyse_message("There are no towels")["needs_repair"])

    def test_comments(self):
        self.assertTrue(rules.analyse_comment("I use a wheelchair")["needs_floor1"])
        self.assertEqual(rules.analyse_comment("We have three kids", "double")["min_type"], "family")
        self.assertFalse(rules.analyse_comment("Celebrating our anniversary")["affects_room"])
        self.assertTrue(rules.analyse_comment("High floor please")["prefer_high"])

    def test_notice(self):
        n = rules.analyse_notice("Water leak on floor 2. Move all guests off floor 2 by 15:30.")
        self.assertEqual(n["close_floors"], [2])
        self.assertTrue(n["evacuate"])
        self.assertEqual(n["deadline"], "15:30")


class TestSafety(unittest.TestCase):
    def test_never_promise_money(self):
        self.assertFalse(safe_reply("Sorry! We will refund you in full."))
        self.assertFalse(safe_reply("You'll get a discount on your next stay."))
        self.assertTrue(safe_reply("I've passed this to our manager, who will contact you."))
        self.assertTrue(safe_reply(template_reply(["refund"], False)))  # our own template is safe

    def test_escalate_follows_topics(self):
        r = Brain.merge_message(rules.analyse_message("I want my money back"), None, "I want my money back")
        self.assertTrue(r["escalate"])
        r = Brain.merge_message(rules.analyse_message("What time is checkout?"), None, "What time is checkout?")
        self.assertFalse(r["escalate"])

    def test_strong_safety_overrides_ai(self):
        text = "There are sparks coming from the socket"
        ai = {"topics": ["room_problem"], "needs_repair": True, "reply": "ok", "source": "ai"}
        self.assertIn("safety", Brain.merge_message(rules.analyse_message(text), ai, text)["topics"])


class TestPlanner(unittest.TestCase):
    def test_hungarian(self):
        cost = [[4, 1, 3], [2, 0, 5], [3, 2, 2]]
        self.assertEqual(hungarian(cost), [1, 0, 2])


class TestRealDayMisses(unittest.TestCase):
    """Cases a real practice day got wrong."""

    def test_burning_smell_is_safety(self):
        r = rules.analyse_message("There is a burning smell coming from the power socket by my bed.")
        self.assertEqual(r["topics"], ["room_problem", "safety"])
        self.assertTrue(r["needs_repair"])

    def test_spanish_broken_shower(self):
        text = "La ducha no funciona, sale muy poca agua. ¿Pueden venir a arreglarla?"
        r = rules.analyse_message(text)
        self.assertEqual(r["topics"], ["room_problem"])
        self.assertTrue(r["needs_repair"])
        self.assertEqual(rules.detect_language(text), "es")
        self.assertTrue(template_reply(r["topics"], True, "Bella Ahmed", text).startswith("Hola Bella"))

    def test_lost_item_near_breakfast_is_not_a_question(self):
        r = rules.analyse_message("I think I left my black jacket in the breakfast area, has anyone handed it in?")
        self.assertEqual(r["topics"], ["lost_property"])

    def test_breakfast_question_still_counts(self):
        r = rules.analyse_message("No hot water this morning. Also what time does breakfast finish?")
        self.assertEqual(r["topics"], ["room_problem", "question"])
        self.assertEqual(rules.analyse_message("Breakfast?")["topics"], ["question"])
        self.assertEqual(rules.detect_language("What time is breakfast tomorrow?"), "en")

    def test_bigger_bed_than_booked(self):
        c = rules.analyse_comment("My sister is joining me now, so we need a bigger bed than I booked.", "single")
        self.assertEqual(c["min_type"], "double")
        self.assertTrue(c["affects_room"])

    def test_no_change_for_harmless_comments(self):
        for text in ("Second visit, we loved it last time.", "We are coming by train.",
                     "Would love more room service options", "Celebrating our anniversary"):
            self.assertFalse(rules.analyse_comment(text, "single")["affects_room"], text)

    def test_cannot_use_stairs(self):
        self.assertTrue(rules.analyse_comment("I can't use stairs, sorry!", "double")["needs_floor1"])

    def test_unknown_booking_is_not_details_known(self):
        b = Booking("B9")
        self.assertFalse(b.details_known)
        b.update({"room_type": "family"})
        self.assertTrue(b.details_known)


class TestPaging(unittest.TestCase):
    BASE = "https://example.test/api/hotel/v1"

    def paths(self, payload, page_no=1, collected=8, page_len=8, last_id="B8"):
        from hotel.api import next_page_requests
        return [(s, p) for s, p, _ in next_page_requests(payload, self.BASE, page_no, collected, page_len, last_id)]

    def test_page_fields(self):
        got = self.paths({"bookings": [], "page": 1, "total_pages": 3})
        self.assertEqual(got[0], ("page", "/bookings?page=2"))

    def test_last_page_stops(self):
        self.assertEqual(self.paths({"bookings": [], "page": 3, "total_pages": 3}), [])
        self.assertEqual(self.paths({"bookings": [], "next": None}), [])
        self.assertEqual(self.paths({"bookings": [], "has_more": False}), [])

    def test_next_link_and_cursor(self):
        got = self.paths({"bookings": [], "links": {"next": self.BASE + "/bookings?page=2&size=8"}})
        self.assertEqual(got[0], ("link", "/bookings?page=2&size=8"))
        got = self.paths({"bookings": [], "next_cursor": "abc"})
        self.assertEqual(got[0], ("cursor", "/bookings?cursor=abc"))

    def test_no_hints_gives_guesses(self):
        from hotel.api import next_page_requests
        got = next_page_requests([{"booking_id": "B1"}], self.BASE, 1, 8, 8, "B8")
        self.assertTrue(got and not any(h for _, _, h in got))
        self.assertIn(("page", "/bookings?page=2", False), got)


if __name__ == "__main__":
    unittest.main()
