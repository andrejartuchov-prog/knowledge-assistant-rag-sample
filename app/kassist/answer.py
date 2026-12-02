"""Answering: an explicit router, fixed statistics queries, and grounded knowledge answers.

Routing rule (the whole rule is in route()):
  * a question part that matches one of STATS_PATTERNS is a statistics question,
    answered by a fixed SQL query over the bookings table;
  * any other part is a knowledge question, answered from hybrid search hits;
  * a question with both kinds of parts is "mixed".

Knowledge answers are extractive: every line is a sentence copied from a corpus
document, cited with that document's id and date. When no sentence answers the
question, the assistant refuses instead of guessing.
"""
import re
from collections import Counter

from . import store
from .textutil import entities, norm, terms, values

STATS_PATTERNS = [
    ("count", re.compile(r"how many times did we book (?P<x>.+?) in the last (?P<m>\d+) months", re.I)),
    ("top", re.compile(r"which consultant books (?P<x>.+?) most often", re.I)),
]
PART_SPLIT = re.compile(r",?\s+and\s+(?=(?:what|which|who|how|when|where|is|does|do)\b)", re.I)

MIN_COVERAGE = 0.5   # share of the question's content terms a sentence must contain
THIN_DOCS = 3        # an entity named in this many documents or fewer has thin data
MAX_MONTHS = 120     # statistics windows longer than this are refused, not computed


def route(question):
    parts = [p.strip(" ?") for p in PART_SPLIT.split(question) if p.strip(" ?")]
    tagged = []
    for p in parts:
        kind = next(((k, m) for k, rx in STATS_PATTERNS if (m := rx.search(p))), None)
        tagged.append(("stats", p, kind) if kind else ("knowledge", p, None))
    kinds = {t[0] for t in tagged}
    return ("mixed" if len(kinds) > 1 else kinds.pop()), tagged


# ------------------------------------------------------------- statistics ----
def resolve_booking_entity(conn, name):
    name = re.sub(r"^the\s+", "", name.strip(), flags=re.I)
    for col in ("hotel", "destination"):
        row = conn.execute(f"SELECT {col} FROM bookings WHERE lower({col}) = lower(%s) LIMIT 1", (name,)).fetchone()
        if row:
            return col, row[0]
    return None, None


def stats_lines(conn, kind, m, as_of):
    col, name = resolve_booking_entity(conn, m.group("x"))
    if not name:
        return None, None
    if kind == "count":
        # Length check first: int() itself fails on numbers with thousands of digits.
        if len(m.group("m")) > 3 or not 1 <= int(m.group("m")) <= MAX_MONTHS:
            return None, name
        months = int(m.group("m"))
        days = 365 if months == 12 else round(months * 365 / 12)
        n = conn.execute(
            f"SELECT count(*) FROM bookings WHERE {col} = %s "
            "AND booking_date > %s::date - %s AND booking_date <= %s",
            (name, as_of, days, as_of)).fetchone()[0]
        text = f"{name} was booked {n} times in the last {months} months."
    else:
        rows = conn.execute(
            f"SELECT consultant, count(*) n FROM bookings WHERE {col} = %s AND booking_date <= %s "
            "GROUP BY consultant ORDER BY n DESC, consultant",
            (name, as_of)).fetchall()
        if not rows:
            return None, name
        top = [r[0] for r in rows if r[1] == rows[0][1]]
        text = (f"{top[0]} books {name} most often." if len(top) == 1
                else f"{' and '.join(top)} book {name} equally often.")
    return [{"text": text, "source_id": "bookings", "date": as_of}], name


def top_consultant(conn, destination, as_of):
    rows = conn.execute(
        "SELECT consultant, count(*) n FROM bookings WHERE destination = %s AND booking_date <= %s "
        "GROUP BY consultant ORDER BY n DESC, consultant", (destination, as_of)).fetchall()
    if not rows or (len(rows) > 1 and rows[1][1] == rows[0][1]):
        return None
    return rows[0][0]


# -------------------------------------------------------------- knowledge ----
def mentions(doc, entity):
    return norm(entity) in norm(doc["title"] + " " + doc["body"])


def destination_of(conn, docs, entity):
    """The destination a named place belongs to, from the corpus itself."""
    e = norm(entity)
    dests = {norm(d["destination"]): d["destination"] for d in docs.values()}
    if e in dests:
        return dests[e]
    row = conn.execute("SELECT destination FROM bookings WHERE lower(hotel) = %s LIMIT 1", (e,)).fetchone()
    if row:
        return row[0]
    titled = Counter(d["destination"] for d in docs.values() if e in norm(d["title"]))
    return titled.most_common(1)[0][0] if titled else None


def knowledge(conn, docs, part, carried, as_of):
    """Return (lines, conflict, assumption, destination) or None when the corpus holds no answer."""
    ents = entities(part) or carried
    for e in ents:
        if not any(mentions(d, e) for d in docs.values()):
            return None
    ent_words = set(terms(" ".join(ents)))
    aspects = set(terms(part)) - ent_words
    hits = store.hybrid_search(conn, part, as_of)
    scored = []
    for h in hits:
        doc = docs[h["doc_id"]]
        if doc["type"] == "management_note":
            continue  # shown separately, never mixed into the answer lines
        if not all(mentions(doc, e) for e in ents):
            continue
        cov = len(aspects & set(terms(h["text"]))) / len(aspects) if aspects else 1.0
        if cov >= MIN_COVERAGE:
            scored.append((cov, h))
    if not scored:
        return None
    best = max(c for c, _ in scored)
    chosen = [h for c, h in scored if c == best]

    # Editions: the newest edition is the answer; older editions are shown as superseded.
    lines, groups = [], {}
    for h in chosen:
        ed = docs[h["doc_id"]]["edition_of"]
        if ed:
            groups.setdefault(ed, []).append(h)
        else:
            lines.append(h)
    for ed, hs in groups.items():
        # Superseded is decided by document date, not by position: every sentence of the
        # newest edition is current, every sentence of an older edition is superseded.
        newest = max(d["date"] for d in docs.values() if d["edition_of"] == ed)
        hs.sort(key=lambda h: (docs[h["doc_id"]]["date"], h["rrf_score"]), reverse=True)
        lines.extend(dict(h, superseded=docs[h["doc_id"]]["date"] < newest) for h in hs)

    out = []
    for h in lines:
        doc = docs[h["doc_id"]]
        text = ("Superseded edition: " + h["text"]) if h.get("superseded") else h["text"]
        out.append({"text": text, "source_id": doc["id"], "date": doc["date"]})

    # Conflict: two different documents (not editions of one) state different values.
    current = [h for h in lines if not h.get("superseded")]
    conflict = False
    for i, a in enumerate(current):
        for b in current[i + 1:]:
            va, vb = values(a["text"]), values(b["text"])
            if a["doc_id"] != b["doc_id"] and va and vb and va != vb:
                conflict = True

    thin = any(sum(1 for d in docs.values() if mentions(d, e)) <= THIN_DOCS for e in ents)
    dest = next((d for d in (destination_of(conn, docs, e) for e in ents) if d), None)
    return out, conflict, thin, dest


def management_note(docs, destination):
    notes = sorted((d for d in docs.values() if d["type"] == "management_note"
                    and norm(d["destination"]) == norm(destination or "")),
                   key=lambda d: d["date"], reverse=True)
    if not notes:
        return None
    d = notes[0]
    return {"text": d["body"].replace("\n", " ").strip(), "source_id": d["id"], "date": d["date"]}


def refused(route_name):
    return {"route": route_name, "refused": True, "lines": [], "conflict": False, "assumption": False,
            "management_note": None, "suggested_consultant": None}


def ask(conn, question, as_of):
    route_name, parts = route(question)
    docs = store.load_docs(conn)
    lines, conflict, assumption, dest, carried = [], False, False, None, []
    for kind, part, stat in parts:
        if kind == "stats":
            sl, name = stats_lines(conn, stat[0], stat[1], as_of)
            if not sl:
                return refused(route_name)
            lines += sl
            carried = [name]
        else:
            k = knowledge(conn, docs, part, carried, as_of)
            if k is None:
                return refused(route_name)
            kl, kc, thin, kd = k
            lines += kl
            conflict = conflict or kc
            assumption = assumption or thin
            dest = dest or kd
    for ln in lines:
        ln["date"] = ln["date"].isoformat()
    note = management_note(docs, dest)
    if note:
        note["date"] = note["date"].isoformat()
    suggested = top_consultant(conn, dest, as_of) if assumption and dest else None
    return {"route": route_name, "refused": False, "lines": lines, "conflict": conflict,
            "assumption": assumption, "management_note": note, "suggested_consultant": suggested}
