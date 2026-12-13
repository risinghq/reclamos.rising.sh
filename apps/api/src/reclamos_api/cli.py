import argparse
import asyncio
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from reclamos_eval.gate import BASELINE, SUBSET
from reclamos_eval.questions import QUESTIONS, QuestionFileError
from rqueue import Queue, Worker  # pyright: ignore[reportMissingTypeStubs]

from reclamos_api.cards import commands as card_commands
from reclamos_api.cards import handoff
from reclamos_api.config import Settings
from reclamos_api.corpus import repository
from reclamos_api.corpus.export import ExportError, export_dataset
from reclamos_api.corpus.jobs import QUEUE_NAME, Pipeline
from reclamos_api.corpus.redact import redactor_from_settings
from reclamos_api.corpus.site import Fetcher
from reclamos_api.corpus.sources import SECTORS
from reclamos_api.corpus.stats import collect_stats, format_stats
from reclamos_api.corpus.store import store_from_settings
from reclamos_api.db import database_pool
from reclamos_api.evaluation import commands as evaluation
from reclamos_api.evaluation.run import DatasetError
from reclamos_api.llm.client import (
    LanguageModel,
    MissingKey,
    UnpricedModel,
    model_for,
)
from reclamos_api.outcomes import commands as outcome_commands
from reclamos_api.outcomes.source import SourceError
from reclamos_api.retrieval.embedder import Embedder, embedder_from_settings
from reclamos_api.rules.sync import stale as rules_stale
from reclamos_api.rules.sync import sync as sync_rules

FIRST_PUBLISHED = date(2003, 1, 1)
LIMA = ZoneInfo("America/Lima")


def _shard(value: str) -> tuple[int, int]:
    index, _, count = value.partition("/")
    try:
        shard = int(index), int(count)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not K/N") from None
    if not 0 <= shard[0] < shard[1]:
        raise argparse.ArgumentTypeError(f"{value!r} needs 0 <= K < N")
    return shard


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reclamos")
    commands = parser.add_subparsers(dest="command", required=True)
    corpus = commands.add_parser("corpus", help="the TRASU resolution corpus")
    actions = corpus.add_subparsers(dest="action", required=True)

    crawl = actions.add_parser(
        "crawl",
        help="discover, download, extract, parse, chunk and embed resolutions",
    )
    crawl.add_argument(
        "--since",
        type=date.fromisoformat,
        default=FIRST_PUBLISHED,
        help="first publication date to list, YYYY-MM-DD (default: %(default)s)",
    )
    crawl.add_argument(
        "--until",
        type=date.fromisoformat,
        default=None,
        help="last publication date to list (default: today in Lima)",
    )
    crawl.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="jobs to run at once; requests stay one per second (default: %(default)s)",
    )
    reindex = actions.add_parser(
        "reindex", help="rebuild the search index from the stored text"
    )
    reindex.add_argument(
        "what",
        choices=("chunks", "embeddings"),
        help="chunks splits and embeds again; embeddings only embeds again",
    )
    reindex.add_argument("--concurrency", type=int, default=4)
    actions.add_parser("stats", help="print what the corpus holds")

    scoring = commands.add_parser(
        "eval", help="score the judged questions against the corpus database"
    )
    scoring.add_argument("--questions", type=Path, default=QUESTIONS)
    scoring.add_argument(
        "--output",
        type=Path,
        default=evaluation.DEFAULT_OUTPUT,
        help="where to write the results as JSON (default: %(default)s)",
    )

    carding = commands.add_parser(
        "cards", help="case cards written offline by the language model"
    )
    card_actions = carding.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("build", "write a card for each resolution without a current one"),
        ("judge", "judge each card without a verdict"),
    ):
        step = card_actions.add_parser(name, help=help_text)
        step.add_argument(
            "--budget-usd",
            type=float,
            required=True,
            help="the most the run may spend; it stops before passing it",
        )
        step.add_argument(
            "--concurrency",
            type=int,
            default=card_commands.DEFAULT_CONCURRENCY,
            help="calls in flight at once (default: %(default)s)",
        )
        step.add_argument(
            "--sector",
            choices=SECTORS,
            default=None,
            help="only this sector's resolutions (default: every sector)",
        )
    card_actions.choices["build"].add_argument(
        "--limit", type=int, default=None, help="write at most N cards"
    )
    report = card_actions.add_parser(
        "report", help="print what the cards hold and drop"
    )
    report.add_argument(
        "--sector",
        choices=SECTORS,
        default=None,
        help="only this sector's cards (default: every sector)",
    )
    card_actions.add_parser(
        "redact",
        help="redact the stored card fields and readings with the current redactor",
    )
    export = card_actions.add_parser(
        "export",
        help="write the cards to write, or the cards to judge, for agent sessions",
    )
    export.add_argument("directory", type=Path, help="an empty or missing directory")
    export.add_argument(
        "--judge",
        action="store_true",
        help="export cards without a verdict (default: resolutions without a card)",
    )
    export.add_argument(
        "--sector",
        choices=SECTORS,
        default=None,
        help="only this sector's resolutions (default: every sector)",
    )
    export.add_argument("--limit", type=int, default=None, help="export at most N")
    export.add_argument(
        "--shard",
        type=_shard,
        default=(0, 1),
        metavar="K/N",
        help="only resolutions whose id is K modulo N, one shard per session",
    )
    export.add_argument(
        "--written-by",
        default=None,
        metavar="WRITER",
        help="with --judge, only the cards this writer stored",
    )
    imports = card_actions.add_parser(
        "import", help="check and store the replies the sessions wrote"
    )
    imports.add_argument("directory", type=Path, help="a directory `export` wrote")
    imports.add_argument(
        "--writer",
        required=True,
        help="who wrote the replies, stored as the model (e.g. claude-code-sonnet)",
    )

    dataset = commands.add_parser(
        "dataset", help="export the corpus as JSONL files for publication"
    )
    dataset_actions = dataset.add_subparsers(dest="action", required=True)
    exporting = dataset_actions.add_parser(
        "export", help="write the redacted corpus as JSONL files"
    )
    exporting.add_argument("directory", type=Path, help="where to write the files")

    outcomes = commands.add_parser(
        "outcomes", help="how the tribunal decided every file, from PUNKU"
    )
    outcome_actions = outcomes.add_subparsers(dest="action", required=True)
    loading = outcome_actions.add_parser(
        "load", help="replace the outcome tables with the PUNKU zip and count them"
    )
    loading.add_argument(
        "--zip", type=Path, default=None, help="read this zip instead of downloading it"
    )

    migrating = commands.add_parser(
        "migrate",
        help="rebuild what an older parser, redactor or rules version derived",
    )
    migrating.add_argument("--concurrency", type=int, default=4)

    rules = commands.add_parser("rules", help="download and index binding rules")
    rules.add_subparsers(dest="action", required=True).add_parser(
        "sync", help="download, consolidate and embed the current legal text"
    )

    gate = commands.add_parser("gate", help="the CI regression gate")
    steps = gate.add_subparsers(dest="action", required=True)
    for name, help_text in (
        (
            "check",
            "fail when fused recall@5 on the fixed index fell below the baseline",
        ),
        ("baseline", "measure the fixed index and rewrite the baseline file"),
        ("subset", "rebuild the fixed index from the corpus database"),
    ):
        step = steps.add_parser(name, help=help_text)
        step.add_argument("--questions", type=Path, default=QUESTIONS)
        step.add_argument("--subset", type=Path, default=SUBSET)
        if name == "subset":
            step.add_argument(
                "--chunks",
                type=int,
                default=evaluation.DEFAULT_CHUNK_BUDGET,
                help="chunks to keep, at least the answers (default: %(default)s)",
            )
        else:
            step.add_argument("--baseline", type=Path, default=BASELINE)
    return parser


async def crawl(
    settings: Settings,
    fetcher: Fetcher,
    embedder: Embedder,
    *,
    window: tuple[date, date] | None,
    reset: str | None = None,
    concurrency: int,
) -> None:
    """Run every job until the queue is empty. `window` lists that publication
    range first; `reset` forgets "chunks" or "embeddings" so they are redone."""
    async with database_pool(
        settings.database_url, queue_schema=settings.queue_schema
    ) as pool:
        queue = Queue(pool, name=QUEUE_NAME, schema=settings.queue_schema)
        pipeline = Pipeline(
            pool,
            queue,
            store_from_settings(settings),
            fetcher,
            embedder,
            redactor_from_settings(settings),
        )
        pipeline.register()
        if reset is not None:
            async with pool.acquire() as connection:
                if reset == "chunks":
                    await repository.reset_chunks(connection)
                else:
                    await repository.reset_embeddings(connection, embedder.model)
        if window is not None:
            await pipeline.enqueue_discovery(*window)
        await pipeline.enqueue_unfinished()
        worker = Worker(queue, worker_id="reclamos-crawl", concurrency=concurrency)
        while True:
            await worker.drain()
            # A failed attempt waits out its backoff, so drain can return while
            # retries are still scheduled.
            if (await queue.stats()).depth == 0:
                break
            await asyncio.sleep(1)


async def rules(
    settings: Settings, embedder: Embedder, *, only_stale: bool = False
) -> dict[str, int]:
    async with database_pool(
        settings.database_url, queue_schema=settings.queue_schema
    ) as pool:
        if only_stale:
            async with pool.acquire() as connection:
                if not await rules_stale(connection):
                    return {}
        return await sync_rules(
            pool,
            store_from_settings(settings),
            embedder,
            redactor_from_settings(settings),
        )


async def migrate(
    settings: Settings, fetcher: Fetcher, embedder: Embedder, *, concurrency: int
) -> str:
    """Bring the data that versioned code derived up to this build: resolutions
    of an older parser or redactor, rule documents of an older build, and cards
    of an older redactor. The deploy runs it after each release."""
    try:
        await crawl(settings, fetcher, embedder, window=None, concurrency=concurrency)
    finally:
        await fetcher.aclose()
    synced = await rules(settings, embedder, only_stale=True)
    return "\n".join(
        [
            f"rule passages rebuilt: {sum(synced.values())}",
            await card_commands.redact(settings),
            await stats(settings),
        ]
    )


async def stats(settings: Settings) -> str:
    async with database_pool(
        settings.database_url, queue_schema=settings.queue_schema
    ) as pool:
        return format_stats(
            await collect_stats(pool, queue_schema=settings.queue_schema)
        )


async def run(
    arguments: argparse.Namespace,
    settings: Settings,
    fetcher: Fetcher | None,
    embedder: Embedder | None,
    model: LanguageModel | None = None,
) -> str:
    if arguments.command == "eval":
        return await evaluation.run_eval(
            settings,
            embedder or embedder_from_settings(settings),
            questions_path=arguments.questions,
            output=arguments.output,
        )
    if arguments.command == "gate":
        return await run_gate(arguments, settings, embedder)
    if arguments.command == "cards":
        return await run_cards(arguments, settings, model)
    if arguments.command == "dataset":
        return await export_dataset(settings, arguments.directory)
    if arguments.command == "outcomes":
        return await outcome_commands.load(settings, arguments.zip)
    if arguments.command == "rules":
        counts = await rules(settings, embedder or embedder_from_settings(settings))
        return "\n".join(f"{slug}: {count}" for slug, count in counts.items())
    if arguments.command == "migrate":
        return await migrate(
            settings,
            fetcher or Fetcher.create(),
            embedder or embedder_from_settings(settings),
            concurrency=arguments.concurrency,
        )
    if arguments.action in ("crawl", "reindex"):
        fetcher = fetcher or Fetcher.create()
        embedder = embedder or embedder_from_settings(settings)
        crawling = arguments.action == "crawl"
        try:
            await crawl(
                settings,
                fetcher,
                embedder,
                window=(
                    (arguments.since, arguments.until or datetime.now(LIMA).date())
                    if crawling
                    else None
                ),
                reset=None if crawling else arguments.what,
                concurrency=arguments.concurrency,
            )
        finally:
            await fetcher.aclose()
    return await stats(settings)


async def run_cards(
    arguments: argparse.Namespace,
    settings: Settings,
    model: LanguageModel | None,
) -> str:
    if arguments.action == "report":
        return await card_commands.report(settings, sector=arguments.sector)
    if arguments.action == "redact":
        return await card_commands.redact(settings)
    if arguments.action == "export":
        return await handoff.export_pass(
            settings,
            arguments.directory,
            "judge" if arguments.judge else "write",
            sector=arguments.sector,
            limit=arguments.limit,
            shard=arguments.shard,
            written_by=arguments.written_by,
        )
    if arguments.action == "import":
        return await handoff.import_pass(
            settings, arguments.directory, writer=arguments.writer
        )
    building = arguments.action == "build"
    if model is None:
        try:
            model = model_for(
                settings, settings.card_model if building else settings.judge_model
            )
        except (MissingKey, UnpricedModel) as error:
            raise SystemExit(str(error)) from None
    if building:
        return await card_commands.build(
            settings,
            model,
            budget_usd=arguments.budget_usd,
            concurrency=arguments.concurrency,
            limit=arguments.limit,
            sector=arguments.sector,
        )
    return await card_commands.judge(
        settings,
        model,
        budget_usd=arguments.budget_usd,
        concurrency=arguments.concurrency,
        sector=arguments.sector,
    )


async def run_gate(
    arguments: argparse.Namespace, settings: Settings, embedder: Embedder | None
) -> str:
    """`check` and `baseline` need no model: the fixed index holds its vectors."""
    if arguments.action == "subset":
        return await evaluation.gate_subset(
            settings,
            embedder or embedder_from_settings(settings),
            questions_path=arguments.questions,
            subset_path=arguments.subset,
            chunk_budget=arguments.chunks,
        )
    step = (
        evaluation.gate_check
        if arguments.action == "check"
        else evaluation.gate_baseline
    )
    return await step(
        settings,
        questions_path=arguments.questions,
        subset_path=arguments.subset,
        baseline_path=arguments.baseline,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    fetcher: Fetcher | None = None,
    embedder: Embedder | None = None,
    model: LanguageModel | None = None,
) -> None:
    """Run a `reclamos` command. `fetcher`, `embedder` and `model` replace the
    HTTP client, the embedding model and the language model."""
    arguments = build_parser().parse_args(argv)
    try:
        print(
            asyncio.run(
                run(arguments, Settings.from_environment(), fetcher, embedder, model)
            )
        )
    except (DatasetError, QuestionFileError, SourceError, ExportError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
