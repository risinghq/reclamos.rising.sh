<a href="https://rising.sh"><picture><source media="(prefers-color-scheme: dark)" srcset="https://rising.sh/brand/rising-sh-dark.svg"><img alt="rising.sh" src="https://rising.sh/brand/rising-sh-light.svg" height="28"></picture></a>

# reclamos

Reclamos answers Spanish telecom questions from public OSIPTEL TRASU
resolutions. It cites the quoted passage behind each answer and refuses when the
corpus does not support one. It is not legal advice.

Install the pinned tools with [mise](https://mise.jdx.dev/), then install the
workspace dependencies:

```console
mise install
mise run install
```

Start the complete local stack:

```console
docker compose up --build
```

Run `bun run --cwd apps/web dev` for the Spanish search page at
<http://localhost:5173>. It calls the API at <http://localhost:8000>. The API
health check is available at <http://localhost:8000/health>.

The repository contains the FastAPI service in `apps/api`, the React web app in
`apps/web`, the evaluation package in `packages/eval`, and the production
Compose stack in `deploy`.

Build the corpus of TRASU resolutions and print what it holds with
`reclamos corpus crawl` and `reclamos corpus stats`; see the
[corpus guide](docs/corpus.md). `POST /search` ranks passages of the corpus
against a question; see [retrieval](docs/retrieval.md). `reclamos eval` scores
that search on judged questions; see [evaluation](docs/evaluation.md).
`reclamos cards build` writes a case card per resolution offline, within a spend
budget; see [cards](docs/cards.md). `POST /cases` returns the resolutions most
like a visitor's problem with their cards, and calls no model; see
[cases](docs/cases.md). `reclamos outcomes load` loads how the tribunal decided
every file since 2017 from OSIPTEL's open data, and `POST /cases` attaches those
counts to each case; see [outcomes](docs/outcomes.md).

Run the quality gate with:

```console
mise run check
```

[architecture.md](architecture.md) maps the code and runtime. The
[manual](docs/readme.md) indexes the guides for each subsystem and for
operations. Agent rules live in [AGENTS.md](AGENTS.md).
