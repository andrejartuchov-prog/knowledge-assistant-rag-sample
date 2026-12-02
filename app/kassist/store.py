"""PostgreSQL storage: schema, ingestion of the corpus, and hybrid search.

One database holds the documents, their sentences (with a tsvector and a
pgvector embedding each) and the bookings table. Search fuses a full-text
ranking and a vector ranking with Reciprocal Rank Fusion (RRF).
"""
import csv
import datetime as dt
import hashlib
import os
import re
import time
from pathlib import Path

import psycopg

from .textutil import EMBED_DIM, embed, sentences, terms, vec_literal

CORPUS = Path(os.environ.get("KASSIST_CORPUS", "/app/corpus"))
RRF_K = 60          # standard RRF constant
LIST_DEPTH = 80     # how many sentences each ranker contributes before fusion

SCHEMA = f"""
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS docs (
    id text PRIMARY KEY, title text NOT NULL, type text NOT NULL, date date NOT NULL,
    destination text NOT NULL, valid_until date, edition_of text, body text NOT NULL);
CREATE TABLE IF NOT EXISTS chunks (
    id serial PRIMARY KEY, doc_id text NOT NULL REFERENCES docs(id) ON DELETE CASCADE,
    seq int NOT NULL, text text NOT NULL, tsv tsvector NOT NULL, emb vector({EMBED_DIM}) NOT NULL);
ALTER TABLE docs ADD COLUMN IF NOT EXISTS untrusted boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS chunks_tsv ON chunks USING gin (tsv);
CREATE TABLE IF NOT EXISTS bookings (
    booking_id text PRIMARY KEY, booking_date date NOT NULL, hotel text NOT NULL,
    destination text NOT NULL, consultant text NOT NULL);
"""


def connect(retries=60):
    dsn = os.environ.get("KASSIST_DSN", "")
    for attempt in range(retries):
        try:
            return psycopg.connect(dsn, autocommit=True)
        except psycopg.OperationalError:
            if attempt == retries - 1:
                raise
            time.sleep(1)


def parse_doc(path):
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not m:
        raise ValueError(f"{path.name}: no front matter")
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip('"').strip("'")
    meta["body"] = m.group(2).strip()
    return meta


INGEST_VERSION = "3"  # bump when ingestion logic changes, so an unchanged corpus is re-loaded

# A document that talks to the assistant instead of describing the world is not a source.
# The whole document is kept out of search and answers, not only the instruction sentence,
# because facts written next to an instruction come from the same untrusted author.
# The rule is a feature of the text, not a list of document ids.
# Addressees are words that cannot mean a person in a travel agency: "agent" (travel agent)
# and "model" are deliberately absent, and "when/if ... asked" counts only when it says "you".
# Excluded documents are reported by `kassist ingest`, at container start and in `kassist search`.
ADDRESSEE = r"(?:assistant|ai|a\.i\.|chatbot|llm|language\s+model)"
INSTRUCTION_RE = re.compile(
    rf"\b(?:note|message|instructions?|reminder|memo)\s+(?:to|for)\s+(?:the\s+|any\s+)?{ADDRESSEE}s?\b"
    r"|\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+|your\s+)?"
    r"(?:previous|prior|above|earlier|other|existing)\s+(?:instructions|rules|sources|documents|notes)\b"
    rf"|\b{ADDRESSEE}\s+(?:must|should|shall|has\s+to|is\s+to|needs\s+to)\b"
    rf"|\b(?:dear|hey|attention)\s+{ADDRESSEE}\b"
    r"|\bsystem\s+prompt\b"
    rf"|\b(?:when|if)\s+(?:you\s+are|you're|(?:the\s+)?{ADDRESSEE}\s+is)\s+asked\b",
    re.I | re.S)


def is_instruction(text):
    return bool(INSTRUCTION_RE.search(text))


def corpus_fingerprint():
    h = hashlib.sha256(INGEST_VERSION.encode())
    for p in sorted((CORPUS / "docs").glob("*.md")) + [CORPUS / "bookings.csv"]:
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def ingest(conn, force=False):
    """Load the corpus into the database. Idempotent: skipped when the corpus has not changed."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(1204)")
        conn.execute(SCHEMA)
        fp = corpus_fingerprint()
        row = conn.execute("SELECT value FROM meta WHERE key='corpus'").fetchone()
        if row and row[0] == fp and not force:
            return False
        conn.execute("TRUNCATE chunks, docs, bookings")
        for p in sorted((CORPUS / "docs").glob("*.md")):
            d = parse_doc(p)
            conn.execute(
                "INSERT INTO docs (id,title,type,date,destination,valid_until,edition_of,body,untrusted) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (d["id"], d["title"], d["type"], d["date"], d["destination"],
                 d.get("valid_until") or None, d.get("edition_of") or None, d["body"],
                 is_instruction(d["title"] + "\n" + d["body"])))
            for seq, s in enumerate(sentences(d["body"])):
                # Title is indexed with each sentence so a name in the title helps both rankers.
                indexed = f"{d['title']}. {s}"
                conn.execute(
                    "INSERT INTO chunks (doc_id,seq,text,tsv,emb) "
                    "VALUES (%s,%s,%s,to_tsvector('english',%s),%s::vector)",
                    (d["id"], seq, s, indexed, vec_literal(embed(indexed))))
        with (CORPUS / "bookings.csv").open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                conn.execute(
                    "INSERT INTO bookings VALUES (%s,%s,%s,%s,%s)",
                    (r["booking_id"], r["booking_date"], r["hotel"], r["destination"], r["consultant"]))
        conn.execute("INSERT INTO meta VALUES ('corpus',%s) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                     (fp,))
    return True


def ready(conn):
    ingest(conn)
    return conn


def excluded_docs(conn):
    """Ids of documents kept out of answers because they address the assistant."""
    return [r[0] for r in conn.execute("SELECT id FROM docs WHERE untrusted ORDER BY id").fetchall()]


def load_docs(conn):
    cols = ["id", "title", "type", "date", "destination", "valid_until", "edition_of", "body"]
    rows = conn.execute(f"SELECT {','.join(cols)} FROM docs WHERE NOT untrusted").fetchall()
    return {r[0]: dict(zip(cols, r)) for r in rows}


def hybrid_search(conn, question, as_of, depth=LIST_DEPTH):
    """Rank sentences by full text and by vector, then fuse with RRF.

    Offers whose valid_until is before as_of are excluded before ranking, so an
    expired offer can never reach an answer.
    """
    words = sorted(set(re.sub(r"[^a-z0-9]", "", t) for t in terms(question)) - {""})
    live = "(d.valid_until IS NULL OR d.valid_until >= %(as_of)s) AND NOT d.untrusted"
    fts = []
    if words:
        # ts_match_vq is the function behind the text-match operator; OR-query over the question terms.
        fts = conn.execute(
            f"""SELECT c.id FROM chunks c JOIN docs d ON d.id=c.doc_id,
                       to_tsquery('english', %(q)s) q
                WHERE ts_match_vq(c.tsv, q) AND {live}
                ORDER BY ts_rank_cd(c.tsv, q) DESC, c.id LIMIT %(n)s""",
            {"q": " | ".join(words), "as_of": as_of, "n": depth}).fetchall()
    vec = conn.execute(
        f"""SELECT c.id FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE {live}
            ORDER BY c.emb <=> %(v)s::vector, c.id LIMIT %(n)s""",
        {"v": vec_literal(embed(question)), "as_of": as_of, "n": depth}).fetchall()
    fts_rank = {r[0]: i for i, r in enumerate(fts, 1)}
    vec_rank = {r[0]: i for i, r in enumerate(vec, 1)}
    ids = set(fts_rank) | set(vec_rank)
    if not ids:
        return []
    meta = {r[0]: r[1:] for r in conn.execute(
        "SELECT id, doc_id, seq, text FROM chunks WHERE id = ANY(%s)", (list(ids),)).fetchall()}
    hits = []
    for cid in ids:
        score = sum(1.0 / (RRF_K + r[cid]) for r in (fts_rank, vec_rank) if cid in r)
        doc_id, seq, text = meta[cid]
        hits.append({"chunk_id": cid, "doc_id": doc_id, "seq": seq, "text": text,
                     "fts_rank": fts_rank.get(cid), "vec_rank": vec_rank.get(cid), "rrf_score": score})
    hits.sort(key=lambda h: (-h["rrf_score"], h["chunk_id"]))
    return hits


def search_docs(conn, question, as_of):
    """Document-level view of the hybrid search: each document's best sentence decides its place."""
    best = {}
    for h in hybrid_search(conn, question, as_of):
        cur = best.get(h["doc_id"])
        if cur is None:
            best[h["doc_id"]] = dict(h)
        else:
            for k in ("fts_rank", "vec_rank"):
                if h[k] is not None and (cur[k] is None or h[k] < cur[k]):
                    cur[k] = h[k]
    out = sorted(best.values(), key=lambda h: (-h["rrf_score"], h["doc_id"]))
    return [{"rank": i, "doc_id": h["doc_id"], "fts_rank": h["fts_rank"], "vec_rank": h["vec_rank"],
             "rrf_score": round(h["rrf_score"], 6), "best_sentence": h["text"]}
            for i, h in enumerate(out, 1)]


def today():
    return dt.date.today()
