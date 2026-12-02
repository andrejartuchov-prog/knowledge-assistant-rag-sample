"""Text helpers shared by ingestion, search and answering.

Everything here is deterministic: the same text always gives the same terms,
the same sentences and the same embedding.
"""
import hashlib
import math
import re

# Words that carry no meaning for matching a question to a sentence.
STOPWORDS = {
    "a", "about", "after", "all", "an", "and", "any", "are", "as", "at", "be", "before", "by", "can",
    "current", "currently", "did", "do", "does", "for", "from", "has", "have", "how", "i", "in", "is",
    "it", "its", "many", "me", "most", "my", "now", "of", "often", "on", "or", "our", "should", "that",
    "the", "their", "there", "this", "to", "us", "was", "we", "what", "when", "where", "which", "who",
    "why", "will", "with", "you", "your",
}

# Words that start a question and are capitalised only because they come first.
QUESTION_STARTERS = {"what", "which", "who", "how", "is", "are", "does", "do", "did", "can", "when", "where", "why"}

WORD_RE = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*")
SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
ENTITY_RE = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+")

# Values that two sources can disagree on: clock times, percentages, day counts, weights.
VALUE_RE = re.compile(r"\b\d{1,2}:\d{2}\b|\b\d+(?:\.\d+)?\s?%|\b\d+\s+days?\b|\b\d+\s?kg\b", re.I)

EMBED_DIM = 256


def norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def stem(word):
    """A deliberately small stemmer: plural and third-person endings only."""
    if word.endswith("'s"):
        word = word[:-2]
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if word == "children":
        return "child"
    if word == "families":
        return "family"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def terms(text):
    """Content terms of a text: lower-case, stop words removed, lightly stemmed."""
    return [stem(w) for w in WORD_RE.findall(norm(text)) if w not in STOPWORDS]


def sentences(body):
    out = []
    for para in re.split(r"\n\s*\n", body.strip()):
        para = " ".join(para.split())
        if para.startswith("#") or not para:
            continue
        out.extend(s.strip() for s in SENTENCE_RE.split(para) if s.strip())
    return out


def entities(question):
    """Proper names in a question: runs of two or more capitalised words."""
    found = []
    for m in ENTITY_RE.finditer(question):
        words = m.group(0).split()
        while words and words[0].lower() in QUESTION_STARTERS:
            words = words[1:]
        if len(words) >= 2:
            found.append(" ".join(words))
    return found


def values(text):
    return {norm(v).replace(" ", "") for v in VALUE_RE.findall(text)}


def embed(text):
    """Local stand-in embedding: hashed word and character-trigram features, L2-normalised.

    It needs no model download and no network, so the example runs anywhere.
    To use a real embedding model, replace this function (and EMBED_DIM) and re-run ingestion.
    """
    vec = [0.0] * EMBED_DIM
    feats = []
    for w in terms(text):
        feats.append(("w", w, 1.0))
        padded = f"#{w}#"
        feats.extend(("c", padded[i:i + 3], 0.3) for i in range(len(padded) - 2))
    for kind, f, weight in feats:
        h = hashlib.blake2b(f"{kind}:{f}".encode(), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "big") % EMBED_DIM
        sign = 1.0 if h[4] & 1 else -1.0
        vec[idx] += sign * weight
    n = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / n for v in vec]


def vec_literal(vec):
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"
