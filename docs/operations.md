# Operations

## Local development

Install the pinned toolchain and dependencies:

```console
mise install
mise run install
```

Run the quality gate:

```console
mise run check
```

Start PostgreSQL, the API, and the worker:

```console
docker compose up --build
```

The API listens on port 8000 and the web app runs separately with
`bun run --cwd apps/web dev` on port 5173. The health response reports
`database.ok`, `queue.ok` and the `commit` the image was built for; both `ok`
fields must be true for a healthy stack.

[`.env.example`](../.env.example) lists every environment variable the API, the
worker and the tests read.

Only `reclamos cards` needs a model key (`ANTHROPIC_API_KEY` or
`OPENROUTER_API_KEY`), and only on the host that builds the cards. The deployed
API needs no key. Keep the keys in a gitignored `.env` with mode 600.
`DAILY_USD_CAP` bounds what every process sharing the database spends in a Lima
day, and `llm_calls` records each call ([model calls](llm.md#spend-limits)).

The API applies `schema.sql` on startup and owns rqueue schema setup. Every
statement in the file can run again. The file describes the desired schema. A
new column goes into its `CREATE TABLE` and, until one deploy has applied it,
also into an `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`. The next schema change
folds that `ALTER` away. A schema change reaches the deployed database on the
next API start and keeps its rows. Code that changes what a stored row should
hold bumps a version, and `reclamos migrate` rebuilds the stale rows
([versioned data](../architecture.md#versioned-data)). A local database holds
nothing that a crawl cannot rebuild. The worker waits for the queue schema for
up to 30 seconds before exiting if the API has not made it ready. The worker
keeps PDFs in the `pdfs` volume.

## Checks

`mise run check` never writes files. It runs these tasks, and CI runs it:

| Task        | Runs                                                                        |
| ----------- | --------------------------------------------------------------------------- |
| `lint`      | Ruff, oxlint with `--deny-warnings`, an oxfmt check of every supported file |
| `typecheck` | basedpyright in strict mode, `tsc -b`                                       |
| `test`      | pytest without the `integration` marker, vitest                             |
| `build`     | the `reclamos-api` and `reclamos-eval` distributions, the web bundle        |

The `check` job of the CI workflow runs `mise run check` on every push to
`master` and every pull request. Each area has its own tasks, such as `lint:py`,
`typecheck:web` and `build:py`. `mise tasks` lists them.

`mise run fix` applies the safe Ruff and oxlint fixes and formats Python,
Markdown, YAML, JSON, CSS, HTML and TypeScript.

The integration tests need a PostgreSQL server with the pgvector and unaccent
extensions. `mise run test:integration` starts `pgvector/pgvector:pg18` with
Docker, or uses the server in `TEST_DATABASE_URL`, and skips when neither
exists. Tests of OCR skip without `pdftoppm` and `tesseract` (see
[corpus](corpus.md)).

The `integration` job of the CI workflow runs, when Python code changes,
`mise run test:integration` and the retrieval gate (`mise run test:gate`)
against a `pgvector/pgvector:pg18` service. The gate fails when fused recall@5
on the fixed index drops more than 2 points below the committed baseline; see
[evaluation](evaluation.md#gate).

## API deploy

The API and its PostgreSQL run on one always-on host with Docker Compose. The
stack is [`deploy/compose.yml`](../deploy/compose.yml), project `reclamos-prod`:
`postgres` (pgvector, data in the `pgdata` volume), `api` (built from
`apps/api/Dockerfile`, with the ~2 GB embedding model baked in) and `tunnel`, a
`cloudflared` container. The stack publishes no port. The Cloudflare tunnel
`reclamos-api` carries `api.reclamos.rising.sh` to `http://api:8000`, and the
DNS record is a proxied CNAME to the tunnel. The API listens only inside the
compose network.

The host keeps its settings in `~/.config/reclamos/prod.env` (mode 600):
`DB_PASSWORD` and `TUNNEL_TOKEN`. Start or change the stack from `deploy/`:

```console
COMMIT_SHA=$(git rev-parse HEAD) docker compose --env-file ~/.config/reclamos/prod.env up -d --build
docker compose --env-file ~/.config/reclamos/prod.env exec -T api reclamos migrate
```

Every `docker compose` command on the stack, `exec` included, needs
`COMMIT_SHA` set, because compose reads the whole file. Any value does for a
command that does not build.

The rate limit and CORS need no setting beyond the compose file:
`WEB_ORIGINS=https://reclamos.rising.sh`. The worker does not run in production,
because the corpus changes only during a crawl. Run `reclamos corpus crawl` and
`reclamos cards` from a checkout against the production database through
`docker compose exec api`.

### Pipeline

Every push to `master` that passes the `check` job and, when it ran, the
`integration` job runs the `deploy` job. A run whose commit is no longer the tip
of `master` stops there: the run for the tip deploys everything up to it. The
job needs the API rolled when `/health` reports a commit that is missing, is not
an ancestor of the pushed one, or is separated from it by a change to a path the
image is built from (`apps/api`, `packages/eval`, `pyproject.toml`, `uv.lock`,
`deploy/compose.yml`). It does not roll it.
[`deploy/deploy.sh`](../deploy/deploy.sh) does, on the host, from a systemd user
timer every five minutes: it fetches `master`, exits when the running commit is
current or no image path changed, and otherwise resets the checkout, rebuilds,
restarts the api and runs `reclamos migrate`. The job then waits up to 30
minutes until `https://api.reclamos.rising.sh/health` reports the commit, and
deploys the web app.

To roll the API at once, run `deploy/deploy.sh` on the host.

### Backups

[`deploy/backup.sh`](../deploy/backup.sh) writes a `pg_dump -Fc` file to
`~/backups/reclamos` every day and keeps the last 14. The database holds the
case cards, which cost money to write again. A timer copies the newest dump to
another place with `rclone`, because the host is a single disk.

Restore a dump into an empty database:

```console
docker compose --env-file ~/.config/reclamos/prod.env exec -T postgres \
  pg_restore -U reclamos -d reclamos --no-owner --no-acl < FILE.dump
```

To redeploy a commit without a push, run the workflow by hand:

```console
gh workflow run ci.yml --ref master
```

## Web deploy

The web app is the Cloudflare Worker `reclamos-web` on the `rising` account.
`apps/web/wrangler.jsonc` serves `apps/web/dist` as static assets on
`reclamos.rising.sh`; the worker has no script. The `deploy` job deploys it on
every run, after the API part succeeds or is skipped, because a static-assets
deploy takes seconds and is idempotent. Deploy runs go one at a time, a deploy
in progress is never cancelled, and a newer push replaces a queued deploy —
harmless, because each run decides from the deployed commit, not the push diff.

The job builds with `VITE_API_URL=https://api.reclamos.rising.sh` and runs
`wrangler deploy`. The organization secrets `CLOUDFLARE_API_TOKEN` and
`CLOUDFLARE_ACCOUNT_ID` already reach the repository; the token needs Workers
edit on the account.

Wrangler is a dev dependency of `apps/web`, so a manual deploy needs no extra
install:

```console
cd apps/web
bun run build
bun x wrangler deploy
```

The page calls the API from the visitor's browser, so `VITE_API_URL` must be set
at build time (the default is `http://localhost:8000`), and the API answers a
browser only from an origin in `WEB_ORIGINS`. There is no rewrite through the
Worker.

## Rate limit

`POST /search` and `POST /cases` share one limit per client address:
`SEARCHES_PER_MINUTE` requests a minute, 30 by default, refilled evenly. Past it
they answer 429 with `Retry-After`. Each search embeds the query on the API's
CPU, so the limit keeps one client from slowing every other visitor. No route
calls a language model, so it does not guard spend.

The count lives in the API process. The client address is the one uvicorn
resolves. The compose file sets `FORWARDED_ALLOW_IPS` to Docker's private range,
which holds the tunnel container, so uvicorn reads the last address in
`X-Forwarded-For`, the one Cloudflare appended. A client cannot forge it,
because uvicorn skips only the trusted addresses from the right.
