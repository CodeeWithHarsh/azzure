"""Keyword rules for comments, messages and notices.

These always run. They are the fallback when no AI service is configured or
the AI call fails, and a safety net on top of the AI for the things that
must never be missed (someone could get hurt).
"""
import re
from typing import Optional

from .model import empty_constraints, norm_type

TOPICS = ["room_problem", "noise", "late_arrival", "early_checkin", "refund", "lost_property", "safety", "question"]

_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "a": 1, "an": 1}


def _rx(p: str) -> re.Pattern:
    return re.compile(p, re.IGNORECASE)


# ------------------------------------------------------------- comments
STEP_FREE = _rx(
    r"wheel ?chair|mobility|crutch|walking (frame|stick|aid)|\bwalker\b|zimmer|rollator|"
    r"(can'?t|cannot|can not|unable to|struggle (to|with)|difficult(y)? (with|using|climbing)|hard (to|for me to)) "
    r"(do |use |manage |climb |walk up |get up |go up )?(the )?(stairs|steps)|"
    r"no (stairs|steps)|avoid(ing)? (the )?(stairs|steps)|step[- ]?free|without (stairs|steps)|"
    r"broken (leg|ankle|foot|hip)|(knee|hip) (surgery|replacement|operation)|bad (knees?|hips?|back)|"
    r"disab|limited mobility|accessib|\bcane\b|mobility scooter|"
    r"recover(ing|y)? (from )?(an? |my |his |her )?(operation|surgery|injury|hip|knee)|"
    r"(leg|foot|ankle|knee) (is )?in (a )?(cast|plaster|brace|boot)|\bin a (cast|wheelchair)\b|"
    r"sprain(ed)? (ankle|knee)|(knee|hip|back) (pain|problems?|injury)|can'?t walk (far|much|long|well)|"
    r"(elderly|frail|old) (mother|father|parent|mum|mom|dad|grand\w+)|"
    r"(can'?t|cannot|unable to) (climb|walk up)\b|"
    # Spanish, French, German, Italian, Portuguese
    r"silla de ruedas|muletas|sin escaleras|no puedo subir|fauteuil roulant|b[ée]quilles|sans escalier|"
    r"rollstuhl|kr[uü]cken|keine treppen|sedia a rotelle|stampelle|senza scale|cadeira de rodas|muletas")
GROUND_FLOOR = _rx(r"ground floor|ground level|floor (1|one)\b|(1st|first) floor|lowest floor")
HIGH_FLOOR = _rx(r"high(er|est)? floor|top floor|upper floor|good view|nice view|a view|as high as")
LOW_FLOOR = _rx(r"low(er|est)? floor|afraid of heights|fear of heights|scared of heights|vertigo|not too high")
FLOOR_N = _rx(r"(?:floor|level) ([1-4])\b|\b([1-4])(?:st|nd|rd|th) floor")
NOT_FLOOR_N = _rx(r"(?:not|no|never|avoid)(?: on)?(?: the)? (?:floor|level) ([1-4])\b|"
                  r"(?:not|no|never|avoid)(?: on)?(?: the)? ([1-4])(?:st|nd|rd|th) floor")
ROOM_N = _rx(r"\broom (\d{3})\b")
NOT_ROOM_N = _rx(r"(?:not|never|avoid|don'?t (?:want|give)(?: us| me)?)(?: [a-z]+){0,3} room (\d{3})")
KIDS = _rx(r"(\d+|one|two|three|four|five|six) (?:small |young |little )?(?:kids|children|child|boys|girls|little ones)")
FAMILY_ROOM = _rx(r"family room|extra beds|room for (all|the) (of us|family)|"
                  r"\b(three|four|five|six|3|4|5|6) (of us|people|adults|guests|persons)\b")
EXTRA_BED = _rx(r"extra bed")
# One size up from what was booked: single -> double, double -> family.
BIGGER = _rx(r"(bigger|larger|wider) (room|bed)|more (space|room)(?! service)|"
             r"(bigger|larger) than (i|we) (booked|ordered|reserved|paid for)")
DOUBLE_BED = _rx(r"double bed|queen bed|king bed|twin beds|two beds")
PARTNER = _rx(r"(my|our) (wife|husband|partner|girlfriend|boyfriend|fianc[ée]e?|friend|sister|brother|mother|mum|mom|"
              r"father|dad|son|daughter|cousin|colleague|aunt|uncle|grand\w+|niece|nephew)s? "
              r"(is |are |will be |'s )?(now |also |then |going to be )?(join|com|travel|stay|be with)|"
              r"two of us|both of us|another (person|guest|adult)|plus one|one more (person|guest|adult)|"
              r"\b(is|are|will be) joining (me|us)")
JOINING_US = _rx(r"join(ing)? us|with us|the three of us")
NEAR = _rx(r"(?:same floor as|next to|near|close to|beside) (?:my |our |the )?([a-z]+ )?(?:booking |room )?#?([A-Za-z]*\d+)")


def analyse_comment(comment: str, booked_type: str = "single", children: int = 0) -> dict:
    c = empty_constraints()
    text = (comment or "").strip()
    if not text:
        return c
    why = []
    if STEP_FREE.search(text):
        c["needs_floor1"] = True
        why.append("mobility / no stairs")
    elif GROUND_FLOOR.search(text):
        c["preferred_floors"] = [1]
        why.append("asked for floor 1")
    if HIGH_FLOOR.search(text):
        c["prefer_high"] = True
        why.append("high floor")
    if LOW_FLOOR.search(text):
        c["prefer_low"] = True
        why.append("low floor")
    avoid_f = {int(a or b) for a, b in NOT_FLOOR_N.findall(text)}
    for a, b in FLOOR_N.findall(text):
        f = int(a or b)
        if f not in avoid_f and f not in c["preferred_floors"] and not c["needs_floor1"]:
            c["preferred_floors"].append(f)
            why.append(f"floor {f}")
    c["avoid_floors"] = sorted(avoid_f)
    avoid_r = set(NOT_ROOM_N.findall(text))
    c["avoid_rooms"] = sorted(avoid_r)
    c["preferred_rooms"] = [r for r in ROOM_N.findall(text) if r not in avoid_r]

    # Party size
    kids = 0
    for n in KIDS.findall(text):
        kids = max(kids, int(n) if n.isdigit() else _NUM.get(n.lower(), 0))
    if FAMILY_ROOM.search(text) or kids >= 2:
        c["min_type"] = "family"
        why.append("family room needed")
    elif EXTRA_BED.search(text) or kids == 1:
        c["min_type"] = "family" if booked_type in ("double", "family") else "double"
        why.append("extra bed / child")
    elif BIGGER.search(text) and booked_type in ("single", "double"):
        c["min_type"] = "double" if booked_type == "single" else "family"
        why.append(f"bigger than booked ({c['min_type']})")
    elif PARTNER.search(text) and booked_type == "single":
        c["min_type"] = "double"
        why.append("two people")
    elif PARTNER.search(text) and booked_type == "double" and JOINING_US.search(text):
        c["min_type"] = "family"
        why.append("one more person")
    elif DOUBLE_BED.search(text) and booked_type == "single":
        c["min_type"] = "double"
        why.append("double bed")
    m = NEAR.search(text)
    if m:
        c["same_floor_as"] = m.group(2)
    c["affects_room"] = bool(why or c["avoid_rooms"] or c["preferred_rooms"] or c["avoid_floors"] or c["same_floor_as"])
    c["why"] = ", ".join(why)
    return c


# ------------------------------------------------------------- messages
R_REFUND = _rx(r"refund|money back|reimburs|compensat|discount|charged (me )?twice|pay (me|us) back|"
               r"want (my|our) money|give (me|us) (my|our)? ?money|partial (refund|credit)|cash back|"
               r"shouldn'?t (have to )?pay|not paying|won'?t pay")
# Strong signs that someone could get hurt. These are never overridden.
R_SAFETY_STRONG = _rx(
    r"\bfire\b(?! exit| escape| door| extinguisher\?)|on fire|smoke|smell(s|ing)? (of )?(gas|burning|smoke)|gas leak|"
    r"carbon monoxide|\bspark|electric(al)? shock|got a shock|shocked me|exposed wir|bare wir|live wir|"
    r"slipp|slipped|\bfell\b|fallen|injur|\bhurt\b|bleed|blood|broken glass|shattered|glass everywhere|"
    r"unconscious|fainted|can'?t breathe|chest pain|allergic reaction|anaphyla|choking|ambulance|"
    r"intruder|someone (is )?trying to (get|break) in|threaten|attack|danger|unsafe|not safe|emergency|"
    r"scald|burned (my|his|her)|burnt (my|his|her)|(baby|child|kid|toddler).{0,40}(window|balcony|socket)|"
    r"sharp edge|loose (railing|handrail|banister)|wobbly (railing|handrail|balcony)|trip(ped)? (over|on)|"
    r"burning (smell|odou?r|plastic|rubber)|(smell|odou?r)s? (like |of )?(something )?(burning|burnt|melting)|"
    r"smells? burnt|scorch|melt(ed|ing) (plug|socket|outlet|wire|cable|cord)|"
    r"(socket|plug|outlet|wire|cable|cord)s? (is |are |got |gets |feels? |was |were |keeps )?"
    r"(very |really |too |extremely )?(hot|smok\w*|melt\w*|burn\w*)|"
    r"electric(al)? (smell|burning)|"
    # Spanish, French, German, Italian, Portuguese
    r"\bfuego\b|incendio|\bhumo\b|chispa|olor a (quemado|gas)|descarga el[eé]ctrica|me (ca[ií]|he ca[ií]do)|herid|"
    r"\bfeu\b|incendie|fum[ée]e|[ée]tincelle|odeur de (br[uû]l[ée]|gaz)|bless[ée]e?s?\b|"
    r"\bfeuer\b|\brauch\b|funken|brandgeruch|verbrannt|gasgeruch|verletz|"
    r"\bfuoco\b|\bfumo\b|scintill|odore di (bruciato|gas)|ferit|"
    r"fuma[çc]a|fa[ií]sca|cheiro de (queimado|g[aá]s)|ferid")
R_SAFETY_WEAK = _rx(r"water (all )?over the floor|wet floor|flood|ceiling (is )?(leak|drip|sagg|crack)")
R_BROKEN = _rx(
    r"broken|\bbroke\b|not working|isn'?t working|doesn'?t work|does not work|won'?t (turn|work|open|close|lock|"
    r"flush|drain|heat|cool|switch|start)|stopped working|out of order|leak|dripping|no hot water|"
    r"only cold water|no (power|electricity|heating)|heating (is )?(off|not)|blocked|clogged|overflow|"
    r"flicker|jammed|stuck|cracked|smashed|dead (bulb|light)|light(s)? (is |are )?(out|off|gone)|"
    r"bulb (is )?(gone|out|blown)|keeps (turning|switching) off|making (a )?(weird|strange|loud) noise|"
    r"(ac|air ?con\w*|heater|radiator|fridge|tv|television|kettle|shower|toilet|tap|lock|door|window|"
    r"safe|remote|socket|light|lamp|fan|hair ?dryer|wi-?fi) (is |are )?(dead|faulty|busted|bust|kaput)|"
    r"(very|so) little water|barely any water|hardly any water|(low|weak) (water )?pressure|no water pressure|only a trickle|"
    # Spanish, French, German, Italian, Portuguese
    r"no funciona|no sirve|est[aá] (rot[oa]|averiad[oa]|estropead[oa])|averiad|estropead|"
    r"sale (muy )?poca agua|no (hay|sale) agua|no hay agua caliente|gotea|fuga de agua|"
    r"ne (marche|fonctionne) (pas|plus)|en panne|cass[ée]e?s?\b|pas d'eau chaude|fuite d'eau|"
    r"funktioniert nicht|geht nicht|kaputt|defekt|kein warmes wasser|tropft|"
    r"non funziona|[eè] rott[oa]|guast[oa]|non c'[eè] acqua calda|perde acqua|"
    r"n[aã]o funciona|quebrad[oa]|estragad[oa]|sem [aá]gua quente")
R_ROOM_OTHER = _rx(r"dirty|filthy|stain|mou?ld|cockroach|\bbugs?\b|bed ?bugs|insect|ants\b|mice|mouse|rat\b|"
                   r"smells? (bad|awful|terrible|horrible)|bad smell|no towels|missing (towels|soap|pillow|blanket)|"
                   r"(too|really|very|freezing) (cold|hot) in (the|my|our) room|room is (freezing|boiling|too)")
R_NOISE = _rx(r"nois|loud|music|party|partying|shout|scream|yelling|banging|barking|snor|thin walls|"
              r"can'?t sleep|keep(s|ing)? (me|us) (awake|up)|construction|drilling|hammering")
R_LATE = _rx(r"(arriv|get there|get in|check.?in|be there|reach|land)\w*.{0,40}\b(late|later|after (9|10|11|midnight)|"
             r"midnight|delay)|delayed|running late|late (flight|train|arrival|check.?in)|missed (my|our|the) "
             r"(flight|train|connection|bus)|stuck in traffic|won'?t (make|be there|arrive) (it )?(until|before|by)|"
             r"will be late|be late")
R_EARLY = _rx(r"early check.?in|check.?in early|check in (at|before) (7|8|9|10|11|noon|\d{1,2}(am|:\d\d))|"
              r"arriv\w* (very )?early|arrive in the morning|earlier check|before (the )?(normal |usual |official )?"
              r"check.?in|room (ready )?(early|earlier|before)|get into (my|our|the) room (early|before)|"
              r"drop (off )?(our|my) (bags|luggage)")
R_LOST = _rx(r"\blost\b|left (my|our|a|an|the) \w+ (in|at|behind)|left (my|our) |forgot|misplac|can'?t find (my|our)|"
             r"lost (and|&) found|missing (my|our)|have you found")
# A real question to the hotel ...
R_QUESTION = _rx(r"\b(what time|when (is|does|do|can)|where (is|are|can|do)|is there|are there|do you (have|offer|know|serve)|"
                 r"how (do|can|much|far|long|late|early)|can (i|we) (get|have|use|park|book|order|bring)|"
                 r"wi-?fi password|check.?out time|recommend|is it possible|could you tell|any chance|"
                 r"is (breakfast|parking|wi-?fi|the (pool|gym|spa|restaurant))|"
                 r"what (is|are) the|which (bus|train|way))\b")
# ... versus a hotel word that is only a question when the guest asks about it
# ("I left my jacket in the breakfast area" is not a question about breakfast).
R_QUESTION_NOUN = _rx(r"\b(breakfast|parking|taxi|airport|restaurant|pool|gym|spa)\b")
R_HAZARD_ROOM = _rx(r"spark|exposed wir|bare wir|live wir|socket|broken glass|shattered|loose (railing|handrail)|"
                    r"sharp edge|ceiling (is )?(leak|drip|sagg|crack|fall)|smoke alarm|fire alarm (is )?(beep|broken)")
R_ROOM_NUM = _rx(r"\broom\s*#?\s*(\d{3})\b|\b([1-4]0[1-5])\b")
R_TIME = _rx(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b|\b(\d{1,2}):(\d{2})\b")


def strong_safety(text: str) -> bool:
    return bool(R_SAFETY_STRONG.search(text or ""))


def analyse_message(text: str) -> dict:
    t = text or ""
    topics = []
    broken = bool(R_BROKEN.search(t))
    safety = strong_safety(t) or (bool(R_SAFETY_WEAK.search(t)) and bool(re.search(r"slip|fall|kid|child|baby|elder", t, re.I)))
    hazard = bool(R_HAZARD_ROOM.search(t)) and not re.search(r"corridor|hallway|lobby|street|outside|stairs|lift|elevator", t, re.I)
    if broken or hazard or R_ROOM_OTHER.search(t) or R_SAFETY_WEAK.search(t):
        topics.append("room_problem")
    if R_NOISE.search(t) and not re.search(r"(fridge|ac|air ?con|fan|heater|pipe)\w* .{0,25}nois", t, re.I):
        topics.append("noise")
    if R_LATE.search(t):
        topics.append("late_arrival")
    if R_EARLY.search(t):
        topics.append("early_checkin")
    if R_REFUND.search(t):
        topics.append("refund")
    if R_LOST.search(t):
        topics.append("lost_property")
    if safety:
        topics.append("safety")
    asks = bool(R_QUESTION.search(t))
    if not asks and R_QUESTION_NOUN.search(t):
        # A hotel word counts as a question when nothing else is going on, or when
        # it sits in a sentence of its own that ends in "?" (and isn't about a lost item).
        if not topics:
            asks = True
        elif "lost_property" not in topics:
            asks = any(s.strip().endswith("?") and R_QUESTION_NOUN.search(s) and not R_BROKEN.search(s)
                       for s in re.findall(r"[^.!?\n]*[.!?]?", t))
    if asks and not (set(topics) & {"early_checkin", "late_arrival"} and t.count("?") <= 1):
        topics.append("question")
    if not topics:
        topics.append("question")
    needs_repair = broken or hazard or bool(R_SAFETY_WEAK.search(t))
    room = None
    m = R_ROOM_NUM.search(t)
    if m:
        room = m.group(1) or m.group(2)
    req = None
    if STEP_FREE.search(t):
        req = empty_constraints()
        req["needs_floor1"] = True
        req["affects_room"] = True
        req["why"] = "message: mobility / no stairs"
    return {
        "topics": [x for x in TOPICS if x in topics],
        "needs_repair": needs_repair,
        "room_mentioned": room,
        "room_requirement": req,
        "new_arrival_time": _find_time(t) if "late_arrival" in topics or "early_checkin" in topics else None,
        "reply": None,
        "source": "rules",
    }


_LANG_WORDS = {
    "es": r"\b(el|la|los|las|de|que|no|es|est[aá]|muy|por favor|gracias|habitaci[oó]n|pueden|puede|hay|agua|"
          r"ducha|y|con|para|una?|mi|nuestra?)\b|[¿¡ñ]",
    "fr": r"\b(le|la|les|des|est|pas|tr[eè]s|merci|s'il vous pla[iî]t|chambre|nous|vous|une?|et|avec|pour|mon|ma|"
          r"il y a|d'eau)\b|[çœ]",
    "de": r"\b(der|die|das|ist|nicht|sehr|bitte|danke|zimmer|wir|sie|ein|eine|und|mit|f[uü]r|mein|meine|kein)\b|[ßäöü]",
    "it": r"\b(il|lo|la|gli|le|di|che|non|[eè]|molto|per favore|grazie|camera|possiamo|potete|una?|e|con|mio|mia)\b",
    "pt": r"\b(o|os|as|de|que|n[aã]o|[eé]|muito|por favor|obrigad[oa]|quarto|podem|uma?|e|com|para|meu|minha)\b|[ãõç]",
}
_LANG_EN = _rx(r"\b(the|is|are|my|our|we|you|please|thanks|thank|room|not|and|with|for|have|there|can|it)\b")


def detect_language(text: str) -> str:
    """'en', or 'es' / 'fr' / 'de' / 'it' / 'pt' when the message is clearly in that language."""
    t = (text or "").lower()
    words = max(1, len(re.findall(r"\w+", t)))
    en = len(_LANG_EN.findall(t))
    best, score = "en", 0
    for lang, pat in _LANG_WORDS.items():
        n = len(re.findall(pat, t))
        if n > score:
            best, score = lang, n
    if best != "en" and score >= 2 and score > en * 1.5 and score / words >= 0.2:
        return best
    return "en"


def _find_time(t: str) -> Optional[str]:
    m = R_TIME.search(t)
    if not m:
        return None
    if m.group(3):
        h = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        mi = int(m.group(2) or 0)
    else:
        h, mi = int(m.group(4)), int(m.group(5))
    if 0 <= h < 24 and 0 <= mi < 60:
        return f"{h:02d}:{mi:02d}"
    return None


# --------------------------------------------------------------- notice
N_ROOM = _rx(r"\b([1-4]0[1-5])\b")
N_ROOM_RANGE = _rx(r"\b([1-4]0[1-5])\s*(?:-|–|to|through)\s*([1-4]0[1-5])\b")
N_FLOOR = _rx(r"(?:floor|level) ([1-4])\b|\b([1-4])(?:st|nd|rd|th) floor|(first|second|third|fourth|top|ground) floor")
N_CLOSE = _rx(r"leak|flood|burst|pipe|water damage|fire|smoke|gas|power (cut|outage|failure)|no power|electric|outage|"
              r"closed?|closing|out of (service|order|use|action)|unusable|evacuat|inspection|must not be used|"
              r"not be used|can'?t be used|cannot be used|unavailable|asbestos|ceiling|mou?ld|pest|bed ?bugs|"
              r"contamin|unsafe|no one (should|may|can) (stay|sleep|be)|empty|vacate|repairs? work|works? on")
N_MOVE = _rx(r"\bmove\b|moved|relocat|evacuat|vacate|must (be )?(empty|emptied|cleared)|get (everyone|all guests|guests) out|"
             r"leave (their|the) rooms?|out of (those|these|the) rooms|transfer")
N_CLEANERS = _rx(r"(?:only|just)(?: have| has| got)? (one|1|a single) cleaner|one (?:of the |of our |of your )?cleaners?"
                 r".{0,30}(?:sick|ill|home|off|left|unavailable|away|quit)|(?:a|one) cleaner .{0,20}(?:home|off|sick)")
N_NO_CLEANERS = _rx(r"no cleaners|both cleaners (are )?(sick|off|home|unavailable|away)")
N_REPAIR_OFF = _rx(r"(repair ?(person|man|woman|technician)|maintenance|handyman|technician).{0,40}"
                   r"(sick|off|unavailable|away|left|gone home|not available|busy all)")
N_CLEAN = _rx(r"\bclean(ed|ing)?\b")
N_TIME = _rx(r"\b(?:by|before|until|till|no later than|deadline:?)\s*(\d{1,2}[:.]\d{2})|\b(\d{1,2}[:.]\d{2})\b")
N_WITHIN = _rx(r"within (\d+) (?:hotel )?(minutes|mins|hours|hour)")
_FLOOR_WORDS = {"first": 1, "ground": 1, "second": 2, "third": 3, "fourth": 4, "top": 4}


def analyse_notice(text: str, now_min: Optional[int] = None) -> dict:
    t = text or ""
    rooms = set(N_ROOM.findall(t))
    for a, b in N_ROOM_RANGE.findall(t):
        if a[0] == b[0]:
            for n in range(int(a[-1]), int(b[-1]) + 1):
                rooms.add(f"{a[0]}0{n}")
    floors = set()
    for a, b, w in N_FLOOR.findall(t):
        f = int(a or b) if (a or b) else _FLOOR_WORDS.get(w.lower())
        if f:
            floors.add(f)
    closing = bool(N_CLOSE.search(t))
    out = {
        "summary": t[:200],
        "deadline": None,
        "close_rooms": sorted(rooms) if closing and rooms else [],
        "close_floors": sorted(floors) if closing and floors else [],
        "evacuate": bool(N_MOVE.search(t)) or bool(re.search(r"evacuat|leak|flood|fire|gas|smoke|unsafe", t, re.I)),
        "close_until": None,
        "priority_clean_rooms": sorted(rooms) if (N_CLEAN.search(t) and not closing) else [],
        "repair_rooms": [],
        "cleaners_available": 0 if N_NO_CLEANERS.search(t) else (1 if N_CLEANERS.search(t) else None),
        "repair_available": False if N_REPAIR_OFF.search(t) else None,
        "assignments": [],
        "booking_updates": [],
        "human_action": "",
        "source": "rules",
    }
    times = [a or b for a, b in N_TIME.findall(t)]
    if times:
        out["deadline"] = times[0].replace(".", ":")
        m = re.search(r"until (\d{1,2}[:.]\d{2})", t, re.I)
        if m:
            out["close_until"] = m.group(1).replace(".", ":")
    m = N_WITHIN.search(t)
    if m and now_min is not None and not out["deadline"]:
        n = int(m.group(1)) * (60 if m.group(2).startswith("h") else 1)
        dl = now_min + n
        out["deadline"] = f"{dl // 60 % 24:02d}:{dl % 60:02d}"
    if not (out["close_rooms"] or out["close_floors"] or out["cleaners_available"] is not None
            or out["repair_available"] is not None or out["priority_clean_rooms"]):
        out["human_action"] = "Rules could not work out what to do. Read the notice and act with hotelctl.py."
    return out


def room_type_word(t: Optional[str]) -> Optional[str]:
    return norm_type(t)
