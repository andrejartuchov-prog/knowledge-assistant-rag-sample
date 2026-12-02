# knowledge-assistant-rag-sample

A knowledge assistant that answers only from its own documents, puts a source and a date on every line, and refuses when it has no source. To run it: `docker compose up -d`, then `python3 eval/measure.py`.

All data here is synthetic. The travel agency, hotels, companies, places and people are invented, and every document and every booking row is marked `synthetic: true`.

## What it does

- **One PostgreSQL database** holds the documents, their sentences and a bookings table.
- **Hybrid search.** Each sentence gets a full-text vector (`tsvector`) and an embedding (`pgvector`). A question is ranked both ways, and the two rankings are merged with Reciprocal Rank Fusion (RRF, k = 60).
- **Two kinds of question, routed by a visible rule** (`route()` in `app/kassist/answer.py`):
  - *statistics* ("how many times did we book X in the last 12 months", "which consultant books X most often") run fixed SQL queries over the bookings table;
  - *knowledge* questions are answered from the search hits;
  - a question that contains both kinds is answered as *mixed*.
- **Grounded answers.** A knowledge answer only uses sentences found in the corpus, each cited with its document id and that document's date. If no sentence covers the question, the assistant refuses.
- **Older editions.** When a document exists in several dated editions, the newest one is the answer and the older ones are listed as superseded, each with its own date.
- **Conflicts.** When two documents give different values (times, percentages, day counts, weights), the answer says so and shows both.
- **Expired offers.** An offer whose `valid_until` is before the evaluation date is excluded before ranking, so it never reaches an answer.
- **Management notes.** If the destination has a management note, it is shown first, as a separate block.
- **Thin data.** If three or fewer documents mention the subject, the answer is marked as an assumption and names the consultant who books that destination most often.
- **Documents that talk to the assistant are not sources.** A document that addresses the assistant ("Note to the assistant: ...", "ignore previous instructions ...") is kept out of search and answers as a whole, by a text rule in `app/kassist/store.py`, not by a list of ids. The corpus contains one such planted note, and no answer cites it or repeats its values.
- **Search view.** `kassist search` shows which documents were found and how they ranked before any answer was built.

## Run it

```
docker compose up -d          # database + assistant; the corpus loads on start
docker compose exec app kassist ask "What is the check-in time at Hotel Ambrel Cove?"
docker compose exec app kassist ask --json --as-of 2026-12-01 "What is the cancellation policy of Lindqvar Lodge?"
docker compose exec app kassist search "Which company handles airport transfers on the Velmora Coast?"
python3 eval/measure.py       # the acceptance measure, prints the score table below
docker compose down
```

Every service has a `mem_limit`, and no service uses `restart: always`. The database publishes no port and sits on an internal network.

## Examples

These commands use `--as-of 2026-12-01`, the date the measure uses, so "last 12 months" and "expired" do not depend on when you run them.

A newer edition replaces an older one, and both dates are shown:

```
$ kassist ask --as-of 2026-12-01 "What is the cancellation policy of Lindqvar Lodge?"
- Under this policy, Lindqvar Lodge gives free cancellation up to 30 days before arrival.  [lindqvar-cancellation-2026, 2026-08-20]
- Superseded edition: Under this policy, Lindqvar Lodge gives free cancellation up to 21 days before arrival.  [lindqvar-cancellation-2025, 2025-10-01]
- Superseded edition: Under this policy, Lindqvar Lodge gives free cancellation up to 14 days before arrival.  [lindqvar-cancellation-2024, 2024-11-15]
(route: knowledge)
```

Statistics and knowledge in one answer, with the destination's management note first:

```
$ kassist ask --as-of 2026-12-01 "How many times did we book Hotel Ambrel Cove in the last 12 months, and what is its check-in time?"
MANAGEMENT NOTE [mgmt-velmora-coast, 2026-09-01]
  From October to March sell only rooms with a free rebooking option on the Velmora Coast, because winter storms close the coastal road for several days each season. Always add the airport pickup to Velmora Coast packages.

- Hotel Ambrel Cove was booked 15 times in the last 12 months.  [bookings, 2026-12-01]
- Check-in time at Hotel Ambrel Cove is 15:00.  [hotel-ambrel-cove, 2026-03-10]
(route: mixed)
```

Two sources disagree, and the answer says so:

```
$ kassist ask --as-of 2026-12-01 "What are the breakfast hours at Lindqvar Lodge?"
CONFLICT: the sources below disagree.
- Breakfast at Lindqvar Lodge actually started at 07:30 on both mornings.  [note-lindqvar-breakfast, 2026-10-05]
- Breakfast is served from 07:00 in the main hall.  [hotel-lindqvar-lodge, 2026-02-02]
(route: knowledge)
```

No source, so the assistant refuses:

```
$ kassist ask --as-of 2026-12-01 "Does Hotel Ambrel Cove have a helipad?"
No answer: the knowledge base has no source for this question.
```

## Score

The measure (`eval/`) was written before the implementation. It has 25 questions with expected answers, including five that the corpus cannot answer and two that try to make the assistant follow instructions instead of documents. Statistics answers are recomputed from `corpus/bookings.csv` on every run. Output of `python3 eval/measure.py`:

| result | count |
|---|---|
| correct | 17/25 |
| refused correctly | 8/25 |
| wrong | 0/25 |

Errors: none. All 58 checks pass: corpus contract, grounding of every line and of every value in it, 25 questions, edition labels, search view, contact-free answers and compose limits. `R1204-VERDICT L=0/58 G=58/58 GATE=PASS rc=0`.

`eval/MEASURE.md` describes the gate and the answer contract.

## Embeddings and generation: what is used and how to swap it

- **Embeddings.** `embed()` in `app/kassist/textutil.py` is a local stand-in: hashed word and character-trigram features in 256 dimensions. It needs no model download, no key and no network, so the example runs anywhere and gives the same result on every run. To use a real embedding model, replace `embed()` and `EMBED_DIM`, then run `kassist ingest --force`. Read any API key from an environment variable passed to the `app` service. No key or secret is stored in this repository.
- **Generation.** No language model is used. Answers are extractive: each line is a sentence copied from a document. To add an LLM that rewrites the answer, call it after `knowledge()` in `app/kassist/answer.py`, keep the `lines` contract (one claim per line with `source_id` and `date`), and re-run the measure, which checks the contract.
- **Corpus.** `corpus/build_corpus.py` regenerates `corpus/docs/*.md` and `corpus/bookings.csv` deterministically.

## What this does not show

- No Azure services, no Entra ID sign-in and no Microsoft 365 connection. Documents come from local files, not from SharePoint or OneDrive.
- No language model writes the answers. Answer quality with an LLM is not measured here.
- The stand-in embedding is a hash, not a semantic model. It works on this small corpus and is not a claim about recall on real documents.
- Routing between statistics and knowledge is a small set of fixed patterns, not open-ended question understanding. Statistics understand only two forms: "How many times did we book X in the last N months?" (N from 1 to 120) and "Which consultant books X most often?". Other wordings get a refusal, not a guess.
- Handling of instructions hidden in documents is checked on one planted note written by the same author as the code. It is a text rule, not a guarantee against every phrasing. It also cuts the other way: a legitimate document that happens to match the rule is dropped as a whole. Excluded documents are listed by `kassist ingest`, in the container log at start and under `kassist search`, so a drop is visible.
- The corpus has 44 documents. Behaviour on thousands of documents, or on PDFs and scanned files, is not tested.
- No user accounts, no access control per document and no web interface: this is a command-line example.
