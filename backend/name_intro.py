"""First-run introduction (Lantern editions): ask the person their name once and save it.

Done here rather than left to the small model, which can say it saved something when it did not."""
import re

TOPIC = "user name"
QUESTION = " By the way, I don't know your name yet. What is your name?"

_NOT_NAMES = set("""a an the no yes yeah yep nope okay ok sure thanks thank you please stop help hello hi hey nothing none nobody
never not maybe skip later what why how who when where which is it its this that there here back ready done fine good great
bad well cold hot warm hurt hurting hurt sick tired scared lost hungry thirsty alone safe dead injured burned burnt cut stuck
so very really just still also now today tonight tomorrow yesterday spelled spelt pronounced if on at in to of for with from
my your our their his her me him them us i we he she they and or but because can could would will should do does did
tell give show open call find make get need want know think look see say ask remember forget delete add save play set
ambulance doctor police dog cat mom dad water fire food shelter pain bleeding blood fever one two three""".split())

_LEAD = r"^\W*(?:(?:hi|hey|hello|oh|um|uh|well|sure|yes|yeah|okay|ok|harvey)\b[,.! ]*)*"
_SAID = r"(?:my name is|my name'?s|the name is|the name'?s|i am|i'?m|it is|it'?s|this is|you can call me|call me)"
_WORD = r"[A-Za-z][A-Za-z'\-]{1,24}"
_REPLY = re.compile(_LEAD + rf"(?P<said>{_SAID}\s+)?(?P<name>{_WORD}(?:\s+{_WORD}){{0,2}})\s*(?:[.!,]+\s*(?:nice to meet you\W*)?)?$", re.I)
_ANYTIME = re.compile(rf"(?i:\b(?:my name is|my name'?s|you can call me|please call me|^call me)\s+)(?P<name>[A-Z][A-Za-z'\-]{{1,24}}(?:\s+[A-Z][A-Za-z'\-]{{1,24}})?)(?=\s*(?:[.!,]|$|\band\b))")
_HAS = re.compile(r"^(?:the )?(?:user'?s? |my )?(?:first |full )?name$|\buser'?s name is\b|^user name\b", re.I)


def _clean(name: str):
    words = name.split()
    if not words or any(w.lower().strip("'-") in _NOT_NAMES or w.lower().endswith("n't") for w in words):
        return None
    return " ".join(w if any(c.isupper() for c in w) else w.capitalize() for w in words)


def find_name(text: str, asked_just_now: bool):
    """The person's name if this message gives it, else None. A bare "Sam." only counts right after the question."""
    text = (text or "").strip().replace("\u2019", "'")
    m = _ANYTIME.search(text)
    if m:
        return _clean(m.group("name"))
    if not asked_just_now:
        return None
    m = _REPLY.match(text)
    if not m or (not m.group("said") and len(m.group("name").split()) > 2):
        return None
    name = m.group("name")
    if len(name.split()) > 1 and name.split()[-1].lower().endswith("ing"):
        return None
    if len(name.split()) == 1 and len(name) > 4 and name.lower().endswith("ing"):
        return None
    return _clean(name)


def knows_name(topics) -> bool:
    return any(_HAS.search(str(t or "").strip()) for t in topics or [])
