# Architecture

Reclamos has four deployable concerns:

```text
browser -> apps/web -> apps/api -> PostgreSQL (pgvector)
                              \-> rqueue jobs -> apps/api worker -> gob.pe
                                                      \-> PDF store (disk or S3)
                                                      \-> embedding model (local)
apps/api reclamos cards (offline) -> Anthropic or OpenRouter
apps/api reclamos outcomes load -> OSIPTEL PUNKU zip -> PostgreSQL
packages/eval -> retrieval metrics and the judged questions
infra -> AWS ECS, RDS, S3, ECR, IAM
```

`apps/api/src/reclamos_api/main.py` creates the FastAPI application and owns the
`/health` route, which reports the commit the deployed image was built for.
`ratelimit.py` limits how often one client may search; see
[operations](docs/operations.md#rate-limit). `db.py` owns the asyncpg startup
boundary, and `health.py` checks PostgreSQL and the rqueue jobs table
separately.

`apps/api/src/reclamos_api/worker.py` registers the worker process. It shares
the API package for the same database and queue configuration. It uses rqueue's
PostgreSQL leases and at-least-once delivery model. Before registering, it polls
for the API-owned queue schema once per second for up to 30 attempts, then exits
with an error if the schema is still unavailable.

`apps/api/src/reclamos_api/corpus/` builds the resolution corpus: `sources.py`
declares each gob.pe collection with its sector, `site.py` crawls gob.pe,
`store.py` holds PDFs behind one interface, `extract.py` reads text and runs
OCR, `redact.py` replaces identifying data in the text with fixed labels,
`chunk.py` splits the redacted text into passages, `parse.py` reads each
resolution, `jobs.py` runs those steps as rqueue jobs, and `stats.py` summarizes
the result. `cli.py` exposes it as the `reclamos` command.
[Corpus](docs/corpus.md) describes the pipeline.

`apps/api/src/reclamos_api/retrieval/` searches the chunks: `embedder.py` runs
the embedding model, `search.py` ranks and fuses, and `api.py` is the
`POST /search` route. [Retrieval](docs/retrieval.md) describes the chunk model,
the indexes and fusion.

`apps/api/src/reclamos_api/llm/` calls the hosted language model offline:
`client.py` holds the `LanguageModel` protocol and the Anthropic and OpenRouter
clients, `spend.py` logs each call to `llm_calls` and refuses calls that could
pass a spend limit, and `quotes.py` checks that a quote is in its text.
[Model calls](docs/llm.md) describes the limits.

`apps/api/src/reclamos_api/cards/` writes one case card per resolution offline,
through those spend limits: `card.py` builds the prompt and checks each quote
against the body, `judge.py` reads each point against its quote, `repository.py`
owns the `cards` table, and `commands.py` is `reclamos cards`.
[Cards](docs/cards.md) describes the check and the commands.

`apps/api/src/reclamos_api/cases/` serves the visitor route: `find.py` groups
the search results by resolution and attaches each served card, and `api.py` is
`POST /cases`. No route calls a model. [Cases](docs/cases.md) describes the
threshold and the response.

`apps/api/src/reclamos_api/outcomes/` counts how the tribunal decided every file
since 2017, from OSIPTEL's open data: `source.py` reads the workbooks,
`labels.py` maps their labels to concepts, `repository.py` loads the tables and
the counts, `commands.py` is `reclamos outcomes load`, and `serve.py` gives
`POST /cases` the `statistics` of each case's file. [Outcomes](docs/outcomes.md)
describes the source and the match.

`apps/api/src/reclamos_api/rules/` indexes fixed legal sources apart from
resolutions. `sources.py` owns the legal source inventory, `sync.py` downloads,
extracts, consolidates and embeds it, and `find.py` returns the best current
passages for `POST /cases`. [Rules](docs/rules.md) describes the sources and
consolidation.

`apps/web/src/App.tsx` is the Spanish search page. It sends the visitor's
problem to `POST /cases` through `api.ts` and shows each case with
`CaseCard.tsx`. `labels.ts` holds the Spanish names of claim types, outcomes and
card fields. Vite builds it as a static client, and a Cloudflare Worker serves
the bundle as assets. The page is built from GitButler's components in
`packages/but-ui` and `packages/but-ui-react`; [Web](docs/web.md) describes
them.

`apps/web/src/Statistics.tsx` writes a case's outcome statistics inside its
card, as Spanish sentences.

`packages/eval/src/reclamos_eval/retrieval.py` scores a ranking of resolutions
(recall, MRR and nDCG), `questions.py` reads the judged question set,
`report.py` summarizes results into the table and the JSON, and `gate.py` holds
the regression gate's baseline rule. The package has no runtime dependency on
the API or web app, so it can run in a clean Python environment.
`apps/api/src/reclamos_api/evaluation/` runs the questions against a database
through the same search code as `POST /search` and builds the gate's fixed
index. [Evaluation](docs/evaluation.md) describes the commands.

`infra/` defines the AWS deployment: an HTTPS application load balancer, ECS
Fargate task definitions and services for the API and worker, PostgreSQL RDS, an
S3 PDF bucket, ECR, the IAM roles those services need, the OIDC role the deploy
job assumes, and the API's DNS records on Cloudflare. Terraform uses an S3
backend with native S3 locking; applying it is an operator action. The CI
workflow deploys the API and the web app on `master`;
[operations](docs/operations.md) describes the pipeline.

## Corpus state

`llm_calls` holds one row per language model call. `llm/spend.py` owns it: it
inserts the row before the call and settles it after.
[Model calls](docs/llm.md#spend-limits) gives the rules.

`rule_documents` holds each fixed legal source and `rule_passages` holds its
current passages. The rules and resolution passages use the same
`embedding_model` row. `resolutions`, `chunks`, `embedding_model`,
`listing_failures` and the rqueue `jobs` table hold the corpus state. The jobs
run in whichever process claims them, the worker
(`python -m reclamos_api.worker`) or `reclamos corpus crawl`, so a row can be
written by either. Jobs are queued by two kinds of actor:

- The CLI starts work from the database. `crawl` queues a `corpus.discover` job
  for its date range and one job for the next stage of every unfinished
  resolution. `migrate` queues the unfinished stages without a date range.
  Nothing else reads the database to decide what to queue, so the worker never
  starts a crawl by itself.
- A running job queues what follows it, in whichever process runs it, worker or
  CLI. `corpus.discover` queues the first missing stage of each resolution it
  lists, or two smaller `corpus.discover` windows when the window is too big.
  Each stage except `corpus.parse`, the last, queues the one after it.

### Resolution

A resolution has one state, the last stage it finished, and may also carry a
failure. The columns that define each state are in `schema.sql`.

| State      | Holds when                                                                      | Entered from                | Actor that makes the transition                            |
| ---------- | ------------------------------------------------------------------------------- | --------------------------- | ---------------------------------------------------------- |
| discovered | the row exists and `downloaded_at` is null                                      | nothing: `discover` inserts | `corpus.discover`, run by the worker or the CLI            |
| downloaded | `downloaded_at` is set and `extracted_at` null                                  | discovered                  | `corpus.download`, run by the worker or the CLI            |
| extracted  | `extracted_at` is set and `redacted_at` is null                                 | downloaded                  | `corpus.extract`, run by the worker or the CLI             |
| redacted   | `redacted_at` is set at the current `redactor_version` and `chunked_at` is null | extracted                   | `corpus.redact`, run by the worker or the CLI              |
| chunked    | `chunked_at` is set and `embedded_at` is null                                   | redacted                    | `corpus.chunk`, run by the worker or the CLI               |
| embedded   | `embedded_at` is set and `parsed_at` is null                                    | chunked                     | `corpus.embed`, run by the worker or the CLI               |
| parsed     | `parsed_at` is set                                                              | embedded                    | `corpus.parse`, run by the worker or the CLI               |
| failed     | `failure_stage` is set                                                          | any state but parsed        | the job of the failing stage, run by the worker or the CLI |

Rules for these transitions:

- A resolution moves forward. A stage that finishes sets its timestamp. Two
  writers clear one. `corpus.redact` clears `chunked_at` and `embedded_at` and
  deletes the chunks when it rewrites the redacted text, because they were built
  from the previous text. `corpus.chunk` clears `embedded_at` when it replaces
  the chunks of a resolution, because their vectors go with them.
  `reclamos corpus reindex` clears more: `chunks` clears `chunked_at` and
  `embedded_at` and deletes the chunks, `embeddings` clears `embedded_at` and
  the vectors.
- `failed` is a flag on the row, not a place after `parsed`. The row keeps the
  state of the last stage it finished, and `failure_stage` names the stage that
  could not finish: `download` on a discovered row, `extract` on a downloaded
  row, `chunk` on an extracted row, `embed` on a chunked row, `parse` on an
  embedded row.
- A job records `failed` only when it cannot succeed: the error is permanent, or
  it is transient and the job is on its last attempt. A transient error with
  attempts left is retried by rqueue and leaves the row as it was.
- A `parse` that finds the text but not every field stores what it found, leaves
  `parsed_at` null and records `failed`.
- A failure is cleared by the success of the stage that failed, and only a
  `crawl` or a `reindex`, which queues the same jobs, starts that retry: it
  queues the stage again, and the job that runs it, in the worker or the CLI,
  clears the failure columns when it finishes. No other code path clears them. A
  failed row is not queued again by itself.
- A job that finds its stage already finished does nothing except queue the next
  stage, so a re-run skips finished work.

### Chunks and vectors

`corpus.chunk` owns the rows of `chunks`: it replaces all the chunks of one
resolution in a transaction and gives them new ids. `corpus.embed` owns their
`embedding` column, and `embedding_model` holds the model that wrote it. The
reset behind `reclamos corpus reindex` writes both too: `chunks` deletes the
chunks, and `embeddings` clears the vectors and sets `embedding_model` to the
configured model. The search API only reads them.

`corpus.embed` reads a resolution's chunks, embeds them without holding a
connection, and then stores each vector by chunk id in one transaction. It
stores nothing, and does not mark the resolution embedded, when:

- a chunk id is gone, because the chunks were replaced or deleted while it ran.
  The job fails that attempt and rqueue runs it again on the new chunks.
- the model that embedded differs from `embedding_model`. The job fails that
  attempt, and rqueue runs it again, so a process that runs the index's model,
  the CLI or a redeployed worker, can embed the resolution. The attempts are
  rqueue's default of three, about one second and then about two apart. If they
  all go to a process with the wrong model, the last one records the failure
  `other_model` on the row, and a later `crawl` or `reindex` queues the stage
  again.

So `reclamos corpus reindex` is safe to run while the deployed worker runs: no
vector of a replaced chunk is stored, and no resolution is marked embedded over
chunks it did not embed. A worker must run the same version as the CLI. One on
an older chunker still chunks to the old rules. One on an older model refuses
the embed jobs it claims, and the reindex can leave resolutions with the failure
`other_model` until the worker is redeployed and a `crawl` runs.

The API and the index must use one model. `POST /search` compares the model it
embeds the query with to `embedding_model`, and answers 503 with both names when
they differ, because the distances between vectors of two models mean nothing.
`mode=text` does not embed, so it keeps answering.

### Versioned data

Five constants name the code that derived a stored row. A row written by another
version is stale.

| Constant           | Module             | Stale rows                                  | Rebuilt by                                    |
| ------------------ | ------------------ | ------------------------------------------- | --------------------------------------------- |
| `REDACTOR_VERSION` | `corpus/redact.py` | redacted resolutions, cards, rule documents | `corpus.redact`, `cards redact`, `rules sync` |
| `PARSER_VERSION`   | `corpus/parse.py`  | parsed fields of a resolution               | `corpus.parse`                                |
| `RULES_VERSION`    | `rules/sync.py`    | rule documents and their passages           | `rules sync`                                  |
| `PROMPT_VERSIONS`  | `cards/card.py`    | cards, which stop being served              | `cards build`, which spends                   |
| `JUDGE_VERSIONS`   | `cards/judge.py`   | card verdicts, which stop being served      | `cards judge`, which spends                   |

`reclamos migrate` rebuilds the first three. It queues every unfinished stage,
drains the queue, rebuilds the rule documents only when `rules.sync.stale` finds
one built by other code, and re-redacts stale cards. It calls no language model,
so it never rewrites a card. The deploy job runs it as a one-off worker task
after each API release ([operations](docs/operations.md#pipeline)).

### Listing failure

| State  | Holds when                    | Actor that makes the transition                                                                   |
| ------ | ----------------------------- | ------------------------------------------------------------------------------------------------- |
| absent | the window has no row         | the initial state. `corpus.discover` clears a row in a window it lists in full, in either process |
| failed | a row exists for a single day | `corpus.discover`, in the worker or the CLI, when that day has more entries than a page shows     |

The only reason is `listing_truncated`. The job ends normally after recording
it, because a retry would show the same page. A failed window is cleared by a
later `corpus.discover` that lists a window containing the day in full, in
either process. Only a `crawl` queues such a job for a date range, so only a
`crawl` starts the clearing.

### Job

rqueue owns the states of a job. Reclamos sets none of them itself: it queues
jobs and returns from handlers, and rqueue does the rest.

| State     | Holds when                                               | Entered from                                  | Actor that makes the transition                                                                                                                                  |
| --------- | -------------------------------------------------------- | --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| pending   | the job waits to be claimed                              | nothing, leased, or a failed or cancelled job | the CLI or a running job queues it; rqueue returns a leased job to pending to retry it; an rqueue operator retries a finished job                                |
| leased    | one process holds the job                                | pending                                       | the worker or the CLI, whichever claims it                                                                                                                       |
| succeeded | the handler returned                                     | leased                                        | rqueue, in the process that ran it                                                                                                                               |
| failed    | the attempts are used up, or the error cannot be retried | leased                                        | rqueue, in the process that ran it. Causes: attempts used up, a handler error not retried, an unknown task name, an undecodable payload, an invalid retry policy |
| cancelled | an operator cancelled the job                            | pending, or leased                            | an rqueue operator (`cancel`); a leased job is cancelled by the process that holds it, or when its lease expires                                                 |

Reclamos code never cancels or retries a job, and nothing in it clears a
`failed` one. An rqueue operator can: `retry` moves a `failed` or `cancelled`
job back to `pending` with more attempts. Without that, the resolution that the
job served is retried by the next `crawl`, which queues a new job for it.
`corpus stats` counts the failed jobs.

The dedupe key of a job is `corpus.<stage>:<resolution id>` for a stage and
`corpus.discover:<start>:<end>` for a window. Queueing a key returns the job
that already holds it. Only a `pending` or `leased` job holds its key, so a
finished job, `succeeded` or `failed`, does not block a later `crawl` from
queueing the same stage or window again. That is how a crawl retries a failure
and re-lists a window, and a second `crawl` while the first still runs queues
nothing twice.
