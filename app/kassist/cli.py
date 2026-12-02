"""Command line: kassist ingest | ask | search | idle."""
import argparse
import datetime as dt
import json
import signal
import sys
import time

from . import answer, store


def as_date(s):
    return dt.date.fromisoformat(s)


def print_answer(a):
    if a["management_note"]:
        n = a["management_note"]
        print(f"MANAGEMENT NOTE [{n['source_id']}, {n['date']}]\n  {n['text']}\n")
    if a["refused"]:
        print("No answer: the knowledge base has no source for this question.")
        return
    if a["assumption"]:
        print("ASSUMPTION: few sources mention this, treat the answer as a guess."
              + (f" Ask {a['suggested_consultant']}, who books this destination most." if a["suggested_consultant"] else ""))
    if a["conflict"]:
        print("CONFLICT: the sources below disagree.")
    for ln in a["lines"]:
        print(f"- {ln['text']}  [{ln['source_id']}, {ln['date']}]")
    print(f"(route: {a['route']})")


def print_search(hits):
    print(f"{'rank':>4}  {'doc_id':<34} {'fts':>4} {'vec':>4}  {'rrf':>8}  best sentence")
    for h in hits:
        fts = h["fts_rank"] if h["fts_rank"] is not None else "-"
        vec = h["vec_rank"] if h["vec_rank"] is not None else "-"
        print(f"{h['rank']:>4}  {h['doc_id']:<34} {fts:>4} {vec:>4}  {h['rrf_score']:8.5f}  {h['best_sentence'][:70]}")


def print_excluded(conn, out=sys.stdout):
    ids = store.excluded_docs(conn)
    print(f"excluded as instructions to the assistant: {len(ids)}" + (f" ({', '.join(ids)})" if ids else ""),
          file=out, flush=True)


def idle():
    """Container main process: load the corpus once, then wait for exec'd commands."""
    conn = store.ready(store.connect())
    print("kassist ready", flush=True)
    print_excluded(conn)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        time.sleep(3600)


def main(argv=None):
    p = argparse.ArgumentParser(prog="kassist")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ingest").add_argument("--force", action="store_true")
    for name in ("ask", "search"):
        sp = sub.add_parser(name)
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--as-of", type=as_date, default=None, help="evaluate as of this date (default: today)")
        sp.add_argument("question")
    sub.add_parser("idle")
    args = p.parse_args(argv)

    if args.cmd == "idle":
        idle()
    conn = store.connect()
    if args.cmd == "ingest":
        changed = store.ingest(conn, force=args.force)
        print("ingested" if changed else "corpus unchanged")
        print_excluded(conn)
        return 0
    store.ready(conn)
    as_of = args.as_of or store.today()
    if args.cmd == "ask":
        a = answer.ask(conn, args.question, as_of)
        print(json.dumps(a, ensure_ascii=False, indent=2) if args.json else "", end="\n" if args.json else "")
        if not args.json:
            print_answer(a)
    else:
        hits = store.search_docs(conn, args.question, as_of)
        if args.json:
            print(json.dumps({"hits": [{k: h[k] for k in ("rank", "doc_id", "fts_rank", "vec_rank", "rrf_score")}
                                       for h in hits]}, indent=2))
        else:
            print_search(hits)
            print_excluded(conn)
    return 0
