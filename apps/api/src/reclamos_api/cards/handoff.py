"""Cards written and judged outside this process, by agent sessions that read
files. `export_pass` writes what a writer or judge reads; the sessions write
one reply per resolution; `import_pass` puts each reply through the same
checks a model reply gets and stores it at no cost.

An export directory holds one pass:

- `handoff.json`: the pass, `write` or `judge`.
- `README.md`: what a session does with the directory.
- `instructions/<sector>.md`: the system prompt and the reply schema.
- `inputs/<id>.txt`: what the writer or judge reads for one resolution.
- `manifest.jsonl`: one line per input, with the versions it was exported at.
- `replies/<id>.json`: written by the sessions.
"""

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from reclamos_api.cards import card, judge, repository
from reclamos_api.config import Settings
from reclamos_api.corpus.redact import redactor_from_settings
from reclamos_api.corpus.sources import Sector
from reclamos_api.db import database_pool

Pass = Literal["write", "judge"]

README = {
    "write": """\
# Card writing

Each line of `manifest.jsonl` names a resolution. For each one:

1. Read `instructions/<sector>.md`. It is your system prompt.
2. Read `inputs/<resolution_id>.txt`.
3. Write `replies/<resolution_id>.json`: one JSON object that follows the
   schema in the instructions, and nothing else.

Every quote must be copied word for word from the input. A point whose quote
is not in the input is dropped on import. Skip a line whose reply exists.
""",
    "judge": """\
# Card judging

Each line of `manifest.jsonl` names a card. For each one:

1. Read `instructions/<sector>.md`. It is your system prompt.
2. Read `inputs/<resolution_id>.txt`: the card's points and their quotes.
3. Write `replies/<resolution_id>.json`: one JSON object that follows the
   schema in the instructions, and nothing else.

Judge each point against its own quote only. Skip a line whose reply exists.
""",
}


def _instructions(system: str, schema: dict[str, Any]) -> str:
    return (
        f"{system.rstrip()}\n\n## Esquema de la respuesta\n\n"
        f"```json\n{json.dumps(schema, ensure_ascii=False, indent=2)}\n```\n"
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def export_pass(
    settings: Settings,
    directory: Path,
    pass_: Pass,
    *,
    sector: Sector | None = None,
    limit: int | None = None,
    shard: tuple[int, int] = (0, 1),
    written_by: str | None = None,
) -> str:
    """Write every resolution without a current card, or every current card
    without a current verdict, to `directory`. Refuses a directory that holds
    anything, so an export never overwrites replies.

    `shard` (K, N) keeps the resolutions whose id is K modulo N. The split
    depends only on the id, so N writers get disjoint sets. `written_by` keeps
    the cards one writer stored, so each judge session reads another writer's
    cards."""
    index, count = shard
    if directory.exists() and any(directory.iterdir()):
        raise SystemExit(f"{directory} is not empty")
    async with (
        database_pool(
            settings.database_url, queue_schema=settings.queue_schema
        ) as pool,
        pool.acquire() as connection,
    ):
        items: list[tuple[int, Sector, str, dict[str, str]]]
        if pass_ == "write":
            sources = [
                s
                for s in await repository.stale_sources(connection, sector)
                if s.resolution_id % count == index
            ][:limit]
            items = [
                (
                    s.resolution_id,
                    s.sector,
                    card.card_input(s.body),
                    {
                        "body_sha256": s.body_sha256,
                        "prompt_version": card.PROMPT_VERSIONS[s.sector],
                    },
                )
                for s in sources
            ]
        else:
            cards = [
                c
                for c in await repository.unjudged(connection, sector, written_by)
                if c[0] % count == index
            ][:limit]
            items = []
            for resolution_id, fields, card_sector in cards:
                text = judge.card_text(fields)
                items.append(
                    (
                        resolution_id,
                        card_sector,
                        text,
                        {
                            "card_sha256": _sha256(text),
                            "judge_version": judge.JUDGE_VERSIONS[card_sector],
                        },
                    )
                )
    for sub in ("instructions", "inputs", "replies"):
        (directory / sub).mkdir(parents=True, exist_ok=True)
    (directory / "handoff.json").write_text(json.dumps({"pass": pass_}) + "\n")
    (directory / "README.md").write_text(README[pass_])
    systems, schema = (
        (card.SYSTEMS, card.SCHEMA)
        if pass_ == "write"
        else (judge.SYSTEMS, judge.SCHEMA)
    )
    sectors: set[Sector] = {item[1] for item in items}
    for name in sorted(sectors):
        (directory / "instructions" / f"{name}.md").write_text(
            _instructions(systems[name], schema)
        )
    with (directory / "manifest.jsonl").open("w") as manifest:
        for resolution_id, item_sector, text, versions in items:
            (directory / "inputs" / f"{resolution_id}.txt").write_text(text)
            line = {"resolution_id": resolution_id, "sector": item_sector, **versions}
            manifest.write(json.dumps(line) + "\n")
    return f"exported {len(items)} for the {pass_} pass to {directory}"


@dataclass
class Imported:
    stored: int = 0
    missing: int = 0
    already: int = 0
    changed: list[int] = field(default_factory=lambda: list[int]())
    unreadable: list[int] = field(default_factory=lambda: list[int]())
    dropped: int = 0

    def summary(self, pass_: Pass, total: int) -> str:
        noun = "cards stored" if pass_ == "write" else "verdicts stored"
        lines = [
            f"{noun}: {self.stored} of {total}",
            f"no reply yet: {self.missing}",
            f"already current: {self.already}",
        ]
        if pass_ == "write":
            lines.append(f"points and readings dropped by the checks: {self.dropped}")
        if self.changed:
            lines.append(
                "changed since export, not stored: " + ", ".join(map(str, self.changed))
            )
        if self.unreadable:
            lines.append("reply unreadable: " + ", ".join(map(str, self.unreadable)))
        return "\n".join(lines)


def _reply(path: Path) -> dict[str, Any] | None:
    try:
        value: Any = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return cast("dict[str, Any]", value) if isinstance(value, dict) else None


async def import_pass(settings: Settings, directory: Path, *, writer: str) -> str:
    """Store each reply in `directory` whose resolution has not changed since
    the export. `writer` names who wrote the replies; it is stored as the
    card's or verdict's model."""
    pass_: Pass = json.loads((directory / "handoff.json").read_text())["pass"]
    manifest = [
        json.loads(line)
        for line in (directory / "manifest.jsonl").read_text().splitlines()
        if line.strip()
    ]
    result = Imported()
    redact = redactor_from_settings(settings).redact
    async with (
        database_pool(
            settings.database_url, queue_schema=settings.queue_schema
        ) as pool,
        pool.acquire() as connection,
    ):
        # What still needs a card or a verdict. A manifest line missing here
        # already has one, from this directory's last import or another writer.
        if pass_ == "write":
            pending: dict[int, Any] = {
                s.resolution_id: s for s in await repository.stale_sources(connection)
            }
        else:
            pending = {
                resolution_id: (fields, card_sector)
                for resolution_id, fields, card_sector in await repository.unjudged(
                    connection
                )
            }
        for line in manifest:
            resolution_id: int = line["resolution_id"]
            path = directory / "replies" / f"{resolution_id}.json"
            if not path.exists():
                result.missing += 1
                continue
            if resolution_id not in pending:
                result.already += 1
                continue
            reply = _reply(path)
            if pass_ == "write":
                source = pending[resolution_id]
                if (
                    source.body_sha256 != line["body_sha256"]
                    or card.PROMPT_VERSIONS[source.sector] != line["prompt_version"]
                ):
                    result.changed.append(resolution_id)
                    continue
                if reply is None:
                    result.unreadable.append(resolution_id)
                    continue
                checked = card.check_card(reply, source.body)
                card.redact_card(checked, redact)
                result.dropped += len(checked.rejected)
                await repository.save_card(
                    connection, source, checked, model=writer, usd=0.0
                )
            else:
                entry = pending[resolution_id]
                if (
                    _sha256(judge.card_text(entry[0])) != line["card_sha256"]
                    or judge.JUDGE_VERSIONS[entry[1]] != line["judge_version"]
                ):
                    result.changed.append(resolution_id)
                    continue
                unsupported = judge.parse_verdict(reply)
                if unsupported is None:
                    result.unreadable.append(resolution_id)
                    continue
                await repository.save_verdict(
                    connection,
                    resolution_id,
                    unsupported,
                    judge_model=writer,
                    sector=entry[1],
                )
            result.stored += 1
    return result.summary(pass_, len(manifest))
