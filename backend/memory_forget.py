"""Forget requests, handled by the app (Lantern editions).

The small model can say "I will forget that" without calling the tool, which leaves the fact saved. So the app works
out what is meant, deletes it, checks that it is gone, and words the reply from what really happened."""
import re

_ASK = re.compile(
    r"^\W*(?:(?:okay|ok|actually|also|now|so|hey|harvey|please|no)\b[,.! ]*)*"
    r"(?:(?:can|could|would|will) you (?:please )?|i (?:want|need|would like) you to |i'd like you to )?"
    r"(?:please )?(?P<verb>forget|erase|delete|remove|wipe)\b(?P<rest>.*)$", re.I | re.S)
# "forget it", "forget about it", "I forget how to..." are not requests to delete a memory
_NOT = re.compile(r"^\W*(?:it|about it|how|to)\b", re.I)
_FILLER = set("""what i told you about my the a an that this these those it please harvey can could would memory memories
remember remembered fact facts thing things saved save of from all everything stored information info detail details
want me your do for anything have is was are said know knew earlier before just now too also s one ones list and or
entry note""".split())
_GENERIC = {"name", "number", "date", "info", "detail"}


def _words(text):
    text = (text or "").lower().replace("’", "'")
    text = re.sub(r"'s\b", "", text)
    out = set()
    for w in re.findall(r"[a-z0-9]+", text):
        out.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def request(text):
    """None if this is not a request to delete a memory, else the set of words saying which one."""
    m = _ASK.match((text or "").strip())
    if not m or _NOT.match(m.group("rest")):
        return None
    rest = m.group("rest")
    if m.group("verb").lower() in ("delete", "remove", "wipe") and not re.search(r"\b(memory|memories|remember\w*|facts?|saved|you know|told you)\b", rest, re.I):
        return None                                   # "delete the file", "remove the splinter"
    everything = bool(re.search(r"\b(everything|all (?:of )?(?:my |your |the )?memor\w+|all you (?:know|remember))\b", rest, re.I))
    return {"*"} if everything else {w for w in _words(rest) if w not in _FILLER and _words(w) and w not in _words(" ".join(_FILLER))}


def matches(said, entries):
    """Topics the words point at. entries: [(topic, fact)]. Whole-topic matches win over partial ones."""
    full, part, in_fact = [], [], []
    for topic, fact in entries:
        words = _words(topic) - {"user", "my", "the"}
        if not words:
            continue
        distinct = words - _GENERIC
        if not distinct:                              # "user name": only "forget my name" means this one
            if said and said <= words:
                full.append(topic)
        elif words <= said:
            full.append(topic)
        elif distinct <= said or (said and said <= words):     # "my dog" points at "dog name" and "dog food"
            part.append(topic)
        elif said and said <= (_words(fact) | words):
            in_fact.append(topic)
    return list(dict.fromkeys(full or part or in_fact))


def handle(said, memory):
    """Delete what was asked for and return (reply, deleted?). Blocking: run it off the event loop."""
    def topics_and_facts():
        found = {}
        for query in [" ".join(sorted(said))] + list(memory.list_all()):
            for hit in memory.search(query, 8):
                if hit.get("topic"):
                    found[hit["topic"]] = hit.get("fact", "")
        for topic in memory.list_all():
            found.setdefault(topic, "")
        return found

    if said == {"*"}:
        return ("I will not erase everything at once. Tell me one thing to forget at a time, or open your memories "
                "page to delete them yourself. Nothing was deleted."), False
    if not said:
        return "What should I forget? Say forget, then what it is about. Nothing has been deleted yet.", False
    found = topics_and_facts()
    hit = matches(said, list(found.items()))
    if not hit:
        return "I did not find anything saved about that, so nothing was deleted.", False
    if len(hit) > 1:
        return (f"I have more than one thing that could be: {', '.join(hit[:5])}. Say forget, then the one you mean. "
                "Nothing has been deleted yet."), False
    result = memory.forget(hit[0])
    if hit[0] in memory.list_all():
        return f"I could not delete what I have about {hit[0]}. {result}", False
    return f"Done. I deleted what I had saved under {hit[0]}.", True


def same_entry(topic, fact, candidates):
    """For a correction saved under a new label: the one existing topic it belongs to, else None.

    Every word of the new label (two or more) must already be in that entry, so "sister birthday" can never
    overwrite "brother birthday". candidates: [{"topic", "fact"}]."""
    words = _words(topic) - {"user", "my", "the"}
    if len(words) < 2:
        return None
    known = {c.get("topic") for c in candidates if c.get("topic")}
    if topic in known:
        return None
    hits = {c["topic"] for c in candidates if c.get("topic") and words <= _words(c["topic"] + " " + c.get("fact", ""))}
    return hits.pop() if len(hits) == 1 else None
