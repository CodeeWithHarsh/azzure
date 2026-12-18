"""Understanding language: booking comments, guest messages and the notice.

Rules give an instant answer. When an AI service is configured it gives a
better one a moment later, which replaces the rules' answer (except that
strong safety words always count). Replies are checked so that we never
promise money back.
"""
import json
import re
from typing import Optional

from . import rules
from .llm import LLM, LLMError
from .model import empty_constraints, norm_type

ROOM_FACTS = (
    "Hotel facts: 20 rooms on floors 1-4 (room 304 is on floor 3). Rooms ending in 1 or 2 are single "
    "(1 person), 3 or 4 double (2 people), 5 family (3+ people). A bigger room than booked is allowed, a "
    "smaller one is not. There is no lift information: guests who cannot use stairs must be on floor 1."
)

COMMENT_SYSTEM = f"""You read hotel booking comments and decide if they change which room suits the guest.
{ROOM_FACTS}
Return ONLY a JSON object with these keys:
"affects_room": true only if the comment changes which room is suitable,
"needs_floor1": true if the guest cannot easily use stairs (wheelchair, crutches, injury, mobility problems, very elderly with walking problems, pram needs step-free access),
"min_room_type": "single" | "double" | "family" | null - only if the party clearly needs a bigger room than booked (more people than the booked type holds, or they explicitly ask for a family room / extra beds),
"preferred_floors": list of floor numbers the guest asks for, or [],
"avoid_floors": list of floor numbers the guest asks to avoid, or [],
"prefer_high": true if they want a high floor / view, "prefer_low": true if they want a low floor (fear of heights etc.),
"preferred_rooms": list of room numbers asked for, "avoid_rooms": list of room numbers to avoid,
"same_floor_as": booking id or guest name they want to be near, or null,
"why": a few words.
Comments about food, celebrations, payment, arrival time, parking, pets etc. do NOT affect the room: return affects_room false with everything empty."""

MESSAGE_SYSTEM = f"""You are the front desk of a small hotel. Classify a guest message and write the reply.
{ROOM_FACTS}
Return ONLY a JSON object with keys:
"topics": a list with EVERY topic that applies, using only these words:
  "room_problem" - something in the guest's room is broken, not working, dirty, missing or wrong,
  "noise" - complaint about noise,
  "late_arrival" - the guest will arrive late or is delayed,
  "early_checkin" - the guest wants to check in / get the room earlier than normal,
  "refund" - the guest asks for money back, a refund, compensation or a discount,
  "lost_property" - something was lost or left behind,
  "safety" - someone could get hurt (fire, smoke, gas smell, sparks, exposed wires, injury, slipping, broken glass, medical problem, threat, a child in danger ...),
  "question" - the guest asks for information (breakfast, wifi, parking, times, directions ...) that the other topics do not cover.
"wants_money_back": true/false,
"someone_could_get_hurt": true/false,
"needs_repair": true if something physical in the room is broken or not working and the repair person should go,
"room_requirement": null, or an object if the message changes which room suits the guest, with keys "needs_floor1" (bool) and "min_room_type" ("double"/"family"/null) and "why",
"new_arrival_time": "HH:MM" if the guest says when they will now arrive, else null,
"reply": 1-3 short, warm sentences to the guest.
Reply rules: never promise or offer money back, refunds, discounts, compensation or free things - if they ask about money say the manager will review it and contact them. If someone could get hurt, say staff and the manager have been alerted right away and to call the emergency services if anyone is in immediate danger. If the repair person is being sent, say so. Do not invent facts such as prices, exact times or policies."""

MESSAGE_EXAMPLES = """Examples:
"The shower is broken and there is water all over the floor, I nearly slipped" -> topics ["room_problem","safety"], needs_repair true
"Our flight is delayed, we will be there around 23:30" -> topics ["late_arrival"], new_arrival_time "23:30"
"Can we check in at 10am? Also what time is breakfast?" -> topics ["early_checkin","question"]
"The people next door have been partying all night, I want a refund" -> topics ["noise","refund"]
"I think I left my phone charger in room 203" -> topics ["lost_property"]
"The TV remote doesn't work" -> topics ["room_problem"], needs_repair true
"There are no towels in our room" -> topics ["room_problem"], needs_repair false
"I smell gas in the corridor" -> topics ["safety"]"""

NOTICE_SYSTEM = f"""You help run a small hotel. Management sent an urgent notice in plain English. Turn it into actions for the hotel program.
{ROOM_FACTS}
Room numbers are 101-105, 201-205, 301-305, 401-405.
Return ONLY a JSON object with keys:
"summary": one sentence,
"deadline": "HH:MM" or null,
"close_rooms": list of room numbers (strings) that must not get new guests,
"close_floors": list of floor numbers that must not get new guests,
"evacuate": true if guests currently in the closed rooms/floors must be moved out,
"close_until": "HH:MM" or null if the closure ends at a time,
"priority_clean_rooms": list of rooms that must be cleaned urgently,
"repair_rooms": list of rooms the repair person must visit,
"cleaners_available": number of cleaners now available, or null if unchanged (normally 2),
"repair_available": false if the repair person is unavailable, true if back, null if unchanged,
"assignments": list of {{"booking_id": "...", "room": "..."}} if the notice says a specific booking must get a specific room,
"booking_updates": list of {{"booking_id": "...", "step_free": true/false/null, "room_type": "single"/"double"/"family"/null}} if the notice corrects a booking,
"human_action": anything the program cannot do by itself that a human should do, or "".
Only include what the notice actually asks for."""


def _clean_list(v) -> list:
    if not isinstance(v, list):
        return []
    return [x for x in v if x not in (None, "")]


MONEY_WORDS = re.compile(r"refund|money back|reimburs|compensat|discount|free (night|stay|of charge)|"
                         r"credit (to|on|your)|voucher|we will pay|we'll pay|waive|no charge|cash back", re.I)


def safe_reply(text: Optional[str]) -> bool:
    if not text or not isinstance(text, str):
        return False
    if len(text) > 700 or MONEY_WORDS.search(text):
        return False
    return True


# A short opening in the guest's own language, followed by the English reply.
_NATIVE = {
    "es": {"hi": "Hola", "base": "Gracias por avisarnos.",
           "safety": "Su seguridad es lo primero: el personal y el gerente ya están avisados.",
           "repair": "Hemos enviado a nuestro técnico a su habitación para arreglarlo lo antes posible.",
           "problem": "Sentimos mucho el problema; nuestro equipo lo resolverá enseguida.",
           "refund": "He pasado su solicitud a nuestro gerente, que se pondrá en contacto con usted.",
           "general": "Nos ocupamos enseguida y le responderemos pronto."},
    "fr": {"hi": "Bonjour", "base": "Merci de nous avoir prévenus.",
           "safety": "Votre sécurité passe avant tout : le personnel et le directeur ont été alertés.",
           "repair": "Nous avons envoyé notre technicien dans votre chambre pour réparer cela au plus vite.",
           "problem": "Nous sommes désolés pour ce problème ; notre équipe s'en occupe tout de suite.",
           "refund": "J'ai transmis votre demande à notre directeur, qui vous contactera.",
           "general": "Nous nous en occupons et revenons vers vous rapidement."},
    "de": {"hi": "Hallo", "base": "Vielen Dank für Ihre Nachricht.",
           "safety": "Ihre Sicherheit geht vor: Unser Personal und der Manager sind bereits informiert.",
           "repair": "Wir haben unseren Techniker zu Ihrem Zimmer geschickt, um es so schnell wie möglich zu reparieren.",
           "problem": "Das Problem tut uns leid; unser Team kümmert sich sofort darum.",
           "refund": "Ich habe Ihre Anfrage an unseren Manager weitergegeben, der sich bei Ihnen melden wird.",
           "general": "Wir kümmern uns darum und melden uns in Kürze."},
    "it": {"hi": "Salve", "base": "Grazie per averci avvisato.",
           "safety": "La sua sicurezza viene prima di tutto: il personale e il direttore sono stati avvisati.",
           "repair": "Abbiamo mandato il nostro tecnico nella sua camera per sistemare il problema il prima possibile.",
           "problem": "Ci scusiamo per il problema; il nostro team se ne occupa subito.",
           "refund": "Ho inoltrato la sua richiesta al nostro direttore, che la contatterà.",
           "general": "Ce ne occupiamo subito e le risponderemo a breve."},
    "pt": {"hi": "Olá", "base": "Obrigado por nos avisar.",
           "safety": "A sua segurança vem em primeiro lugar: a equipa e o gerente já foram avisados.",
           "repair": "Enviámos o nosso técnico ao seu quarto para resolver isto o mais depressa possível.",
           "problem": "Lamentamos o problema; a nossa equipa vai tratar disso de imediato.",
           "refund": "Passei o seu pedido ao nosso gerente, que entrará em contacto consigo.",
           "general": "Vamos tratar disso e responderemos em breve."},
}


def template_reply(topics: list, repair_sent: bool, guest: str = "", text: str = "") -> str:
    english = _english_template(topics, repair_sent, guest)
    lang = rules.detect_language(text) if text else "en"
    w = _NATIVE.get(lang)
    if not w:
        return english
    name = guest.split()[0] if guest else ""
    parts = [f"{w['hi']}{(' ' + name) if name else ''}, {w['base'][0].lower() + w['base'][1:]}"]
    if "safety" in topics:
        parts.append(w["safety"])
    if "room_problem" in topics:
        parts.append(w["repair"] if repair_sent else w["problem"])
    if "refund" in topics:
        parts.append(w["refund"])
    if len(parts) == 1:
        parts.append(w["general"])
    return " ".join(parts) + "\n\n" + english


def _english_template(topics: list, repair_sent: bool, guest: str = "") -> str:
    name = guest.split()[0] if guest else ""
    parts = [f"Hello{(' ' + name) if name else ''}, thank you for letting us know."]
    if "safety" in topics:
        parts.append("Your safety comes first: our staff and the manager have been alerted right away. "
                     "If anyone is in immediate danger, please call the emergency services.")
    if "room_problem" in topics:
        parts.append("I've sent our repair person to your room to fix it as soon as possible." if repair_sent
                     else "I'm sorry about the problem in your room; our team will sort it out right away.")
    if "noise" in topics:
        parts.append("I'm sorry about the noise; our staff will check and ask for quiet.")
    if "late_arrival" in topics:
        parts.append("No problem, your room will be kept for you, so arrive whenever you can.")
    if "early_checkin" in topics:
        parts.append("We'll do our best to have your room ready early and will let you know as soon as it is.")
    if "lost_property" in topics:
        parts.append("I've asked our team to look for it and we'll get back to you.")
    if "refund" in topics:
        parts.append("I can't decide on money matters myself, so I've passed your request to our manager, "
                     "who will contact you.")
    if "question" in topics and len(parts) == 1:
        parts.append("Our front desk will get back to you with the details shortly.")
    return " ".join(parts)


class Brain:
    def __init__(self, llm: LLM, log):
        self.llm = llm
        self.log = log

    # ------------------------------------------------------------ comments
    def comment_rules(self, comment: str, booked_type: str, children: int) -> dict:
        return rules.analyse_comment(comment, booked_type, children)

    def comment_ai(self, comment: str, booked_type: str, children: int, step_free: bool) -> dict:
        user = (f"Booked room type: {booked_type}. Children on booking: {children}. "
                f"Marked step_free: {step_free}.\nComment: \"{comment}\"")
        r = self.llm.ask_json(COMMENT_SYSTEM, user, max_tokens=300)
        c = empty_constraints()
        c["affects_room"] = bool(r.get("affects_room"))
        if not c["affects_room"]:
            c["why"] = str(r.get("why") or "no effect on room")
            return c
        c["needs_floor1"] = bool(r.get("needs_floor1"))
        c["min_type"] = norm_type(r.get("min_room_type"))
        c["preferred_floors"] = [int(x) for x in _clean_list(r.get("preferred_floors")) if str(x).isdigit()]
        c["avoid_floors"] = [int(x) for x in _clean_list(r.get("avoid_floors")) if str(x).isdigit()]
        c["preferred_rooms"] = [str(x) for x in _clean_list(r.get("preferred_rooms"))]
        c["avoid_rooms"] = [str(x) for x in _clean_list(r.get("avoid_rooms"))]
        c["prefer_high"] = bool(r.get("prefer_high"))
        c["prefer_low"] = bool(r.get("prefer_low"))
        c["same_floor_as"] = r.get("same_floor_as") or None
        c["why"] = str(r.get("why") or "")
        return c

    # ------------------------------------------------------------ messages
    def message_rules(self, text: str) -> dict:
        return rules.analyse_message(text)

    def message_ai(self, text: str, context: str) -> dict:
        user = f"{MESSAGE_EXAMPLES}\n\nContext: {context}\nGuest message: \"{text}\""
        r = self.llm.ask_json(MESSAGE_SYSTEM, user, max_tokens=500)
        topics = [t for t in rules.TOPICS if t in (r.get("topics") or [])]
        if r.get("wants_money_back") and "refund" not in topics:
            topics.append("refund")
        if r.get("someone_could_get_hurt") and "safety" not in topics:
            topics.append("safety")
        req = r.get("room_requirement")
        room_req = None
        if isinstance(req, dict) and (req.get("needs_floor1") or norm_type(req.get("min_room_type"))):
            room_req = empty_constraints()
            room_req["affects_room"] = True
            room_req["needs_floor1"] = bool(req.get("needs_floor1"))
            room_req["min_type"] = norm_type(req.get("min_room_type"))
            room_req["why"] = "message: " + str(req.get("why") or "")
        return {
            "topics": [t for t in rules.TOPICS if t in topics] or ["question"],
            "needs_repair": bool(r.get("needs_repair")),
            "room_requirement": room_req,
            "new_arrival_time": r.get("new_arrival_time") or None,
            "reply": r.get("reply") if isinstance(r.get("reply"), str) else None,
            "source": "ai",
        }

    @staticmethod
    def merge_message(rule_r: dict, ai_r: Optional[dict], text: str) -> dict:
        """AI answer wins, but strong safety words always count."""
        if not ai_r:
            out = dict(rule_r)
        else:
            out = dict(ai_r)
            out["room_mentioned"] = rule_r.get("room_mentioned")
            if rules.strong_safety(text) and "safety" not in out["topics"]:
                out["topics"] = [t for t in rules.TOPICS if t in out["topics"] + ["safety"]]
                out["source"] = "ai+rules"
            if not out.get("room_requirement") and rule_r.get("room_requirement"):
                out["room_requirement"] = rule_r["room_requirement"]
        out["escalate"] = "refund" in out["topics"] or "safety" in out["topics"]
        return out

    # -------------------------------------------------------------- notice
    def notice_rules(self, text: str, now_min: Optional[int]) -> dict:
        return rules.analyse_notice(text, now_min)

    def notice_ai(self, text: str, context: str) -> dict:
        user = f"Current hotel state:\n{context}\n\nNotice: \"{text}\""
        r = self.llm.ask_json(NOTICE_SYSTEM, user, max_tokens=700)
        out = rules.analyse_notice("")  # empty template
        out.update({
            "summary": str(r.get("summary") or text[:200]),
            "deadline": r.get("deadline") or None,
            "close_rooms": [str(x) for x in _clean_list(r.get("close_rooms"))],
            "close_floors": [int(x) for x in _clean_list(r.get("close_floors")) if str(x).isdigit()],
            "evacuate": bool(r.get("evacuate")),
            "close_until": r.get("close_until") or None,
            "priority_clean_rooms": [str(x) for x in _clean_list(r.get("priority_clean_rooms"))],
            "repair_rooms": [str(x) for x in _clean_list(r.get("repair_rooms"))],
            "cleaners_available": r.get("cleaners_available") if isinstance(r.get("cleaners_available"), int) else None,
            "repair_available": r.get("repair_available") if isinstance(r.get("repair_available"), bool) else None,
            "assignments": [a for a in _clean_list(r.get("assignments")) if isinstance(a, dict)],
            "booking_updates": [a for a in _clean_list(r.get("booking_updates")) if isinstance(a, dict)],
            "human_action": str(r.get("human_action") or ""),
            "source": "ai",
        })
        return out

    @staticmethod
    def describe(obj: dict) -> str:
        return json.dumps({k: v for k, v in obj.items() if v not in (None, [], "", False)}, ensure_ascii=False)


__all__ = ["Brain", "LLMError", "safe_reply", "template_reply"]
