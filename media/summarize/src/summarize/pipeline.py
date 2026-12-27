"""Month-scale batch summarization: map per-record summaries, then fold them
into one digest. Checkpointed at every step so long runs resume after a crash.

Inputs are JSONL (or a JSON array) of records with at least an id and a text
field; extra fields pass through untouched. A `--month YYYY-MM` filter narrows
the run to one calendar month when records carry a date field.

Outputs (in the out dir):
- summaries.jsonl  one line per record: {id, text_sha, model, prompt_sha, summary, ...}
- reduce-L-K.txt   intermediate fold results (level L, batch K)
- digest.md        the final monthly digest
- report.json      run report {items, summarized, cached, model, ...}
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterator

from .client import ChatClient

SCHEMA_VERSION = 1

MAP_SYSTEM = (
    "You compress source material for a later digest. Write the requested number"
    " of short factual sentences. Keep names, numbers, dates and the gist of any"
    " argument. No commentary, no preamble, no bullet formatting."
)
REDUCE_SYSTEM = (
    "You write a monthly digest from already-summarized items. Group related"
    " topics into short paragraphs, preserve names, numbers and dates, drop"
    " repetition, add nothing that is not in the input."
)
# ~4 chars/token; keep batches well under llama.cpp context with headroom
DEFAULT_BATCH_CHARS = 24_000


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def load_records(path: Path, *, id_key: str, text_key: str) -> list[dict]:
    """Load a JSON array or JSONL file; keep every record as-is."""
    raw = path.read_text(encoding="utf-8")
    if raw.lstrip().startswith("["):
        items = json.loads(raw)
    else:
        items = [json.loads(line) for line in raw.splitlines() if line.strip()]
    out = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"record {i} is not an object")
        if not isinstance(item.get(text_key), str) or not item[text_key].strip():
            raise ValueError(f"record {i} has no non-empty {text_key!r} text field")
        out.append(item)
    return out


_MONTH_RE = re.compile(r"(\d{4})-(\d{2})")


def filter_month(records: list[dict], month: str | None, *, date_key: str) -> list[dict]:
    """Keep records whose date_key starts with 'YYYY-MM'; all records if no month."""
    if month is None:
        return list(records)
    m = _MONTH_RE.fullmatch(month)
    if m is None or not 1 <= int(m.group(2)) <= 12:
        raise ValueError(f"--month must be YYYY-MM with month 01-12, got {month!r}")
    kept = [r for r in records if str(r.get(date_key, "")).startswith(month)]
    if not kept:
        raise ValueError(f"no records dated in {month}")
    return kept


def iter_batches(items: list[dict], budget_chars: int, *, text_key: str) -> Iterator[list[dict]]:
    batch: list[dict] = []
    size = 0
    for item in items:
        n = len(item[text_key])
        if batch and size + n > budget_chars:
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += n
    if batch:
        yield batch


class _Cache:
    """Append-only summaries.jsonl; keyed by (id, text hash, model, prompt hash)."""

    def __init__(self, path: Path, model: str):
        self.path = path
        self.model = model
        self._lock = threading.Lock()
        self._seen: set[tuple[str, str, str]] = set()
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._seen.add((row["id"], row["text_sha"], row["prompt_sha"]))

    def has(self, rid: str, text_sha: str, prompt_sha: str) -> bool:
        return (rid, text_sha, prompt_sha) in self._seen

    def add(self, row: dict) -> None:
        with self._lock:
            self._seen.add((row["id"], row["text_sha"], row["prompt_sha"]))
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _record_id(r: dict, id_key: str, text_key: str) -> str:
    """Stable id: the record's id when present, else a hash-derived synthetic one."""
    val = r.get(id_key)
    if val is None:
        return f"item-{_sha(r[text_key])[:12]}"
    return str(val)


def run_map(
    records: list[dict],
    client: ChatClient,
    out_dir: Path,
    *,
    id_key: str,
    text_key: str,
    sentences: int,
    extra_instructions: str = "",
    workers: int = 4,
) -> dict:
    """Summarize every record; cached records are skipped, results appended live."""
    system = MAP_SYSTEM + (
        f" Use at most {sentences} sentences."
        + (f" {extra_instructions}" if extra_instructions else "")
    )
    prompt_sha = _sha(system + "|" + client.model)
    cache = _Cache(out_dir / "summaries.jsonl", client.model)

    todo: dict[tuple[str, str], str] = {}  # (id, text_sha) -> text, deduplicated
    for r in records:
        rid = _record_id(r, id_key, text_key)
        tsha = _sha(r[text_key])
        if not cache.has(rid, tsha, prompt_sha):
            todo.setdefault((rid, tsha), r[text_key])

    def one(job: tuple[tuple[str, str], str]) -> dict:
        (rid, tsha), text = job
        summary = client.chat(system, text)
        return {
            "id": rid,
            "text_sha": tsha,
            "model": client.model,
            "prompt_sha": prompt_sha,
            "summary": summary,
        }

    done = 0
    if todo:
        first_error: BaseException | None = None
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(one, job) for job in todo.items()]
            for fut in as_completed(futures):
                try:
                    cache.add(fut.result())
                except Exception as exc:  # noqa: BLE001 — drain, then re-raise first
                    if first_error is None:
                        first_error = exc
                    continue
                done += 1
        if first_error is not None:
            raise first_error
    return {"prompt_sha": prompt_sha, "summarized": done, "cached": len(records) - done}


def load_summaries(out_dir: Path, records: list[dict], *, id_key: str, text_key: str,
                   prompt_sha: str) -> list[dict]:
    """Re-read summaries.jsonl in input order, pairing each record with its summary."""
    by_key: dict[tuple[str, str, str], str] = {}
    for line in (out_dir / "summaries.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        by_key[(row["id"], row["text_sha"], row["prompt_sha"])] = row["summary"]
    out = []
    for r in records:
        rid = _record_id(r, id_key, text_key)
        summary = by_key[(rid, _sha(r[text_key]), prompt_sha)]
        out.append({"id": rid, "text": r[text_key], "summary": summary,
                    "source": {k: v for k, v in r.items() if k != text_key}})
    return out


def _reduce_fingerprint(items: list[dict], batch_chars: int) -> str:
    """Hash of everything the fold depends on: the summaries in order + budget."""
    joined = "\x00".join(it["summary"] for it in items) + f"|{batch_chars}"
    return _sha(joined)


def _write_atomic(path: Path, text: str) -> None:
    """Write via a temp file + rename so an interruption never leaves a partial
    checkpoint that a later run would treat as complete."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _part_index(p: Path) -> int:
    """Numeric index of a reduce part (batch 10 must sort after batch 2)."""
    m = re.search(r"(\d+)$", p.stem)
    return int(m.group(1)) if m else 0


def run_reduce(
    items: list[dict],
    client: ChatClient,
    out_dir: Path,
    *,
    batch_chars: int = DEFAULT_BATCH_CHARS,
) -> str:
    """Fold item summaries level by level until one digest remains; resumable.

    Checkpoint files carry a fingerprint of the summaries and batch budget, so
    changed inputs or settings start a fresh fold instead of reusing stale parts.
    """
    fp = _reduce_fingerprint(items, batch_chars)

    def key_for(level: int, idx: int) -> Path:
        return out_dir / f"reduce-{fp}-{level}-{idx}.txt"

    level = 0
    idx = 0
    for batch in iter_batches(items, batch_chars, text_key="summary"):
        dest = key_for(level, idx)
        if not dest.exists():
            joined = "\n\n".join(f"- {it['summary']}" for it in batch)
            _write_atomic(dest, client.chat(REDUCE_SYSTEM, joined))
        idx += 1
    if idx == 1:
        return key_for(0, 0).read_text(encoding="utf-8")

    while True:
        level += 1
        parts = sorted(out_dir.glob(f"reduce-{fp}-{level - 1}-*.txt"), key=_part_index)
        payloads = [{"summary": p.read_text(encoding="utf-8")} for p in parts]
        idx = 0
        for batch in iter_batches(payloads, batch_chars, text_key="summary"):
            dest = key_for(level, idx)
            if not dest.exists():
                joined = "\n\n".join(f"- {it['summary']}" for it in batch)
                _write_atomic(dest, client.chat(REDUCE_SYSTEM, joined))
            idx += 1
        if idx == 1:
            return key_for(level, 0).read_text(encoding="utf-8")
        if idx >= len(parts):
            raise ValueError(
                f"reduce did not converge at level {level} ({len(parts)} parts);"
                " raise --batch-chars"
            )


def run(
    records: list[dict],
    client: ChatClient,
    out_dir: Path,
    *,
    id_key: str = "id",
    text_key: str = "text",
    date_key: str = "date",
    month: str | None = None,
    sentences: int = 3,
    extra_instructions: str = "",
    workers: int = 4,
    batch_chars: int = DEFAULT_BATCH_CHARS,
) -> dict:
    """Full map-reduce run; safe to re-run after interruption at any point."""
    out_dir.mkdir(parents=True, exist_ok=True)
    records = filter_month(records, month, date_key=date_key)
    map_report = run_map(
        records, client, out_dir,
        id_key=id_key, text_key=text_key,
        sentences=sentences, extra_instructions=extra_instructions,
        workers=workers,
    )
    items = load_summaries(out_dir, records, id_key=id_key, text_key=text_key,
                           prompt_sha=map_report["prompt_sha"])
    digest = run_reduce(items, client, out_dir, batch_chars=batch_chars)
    (out_dir / "digest.md").write_text(digest, encoding="utf-8")
    report = {
        "schema_version": SCHEMA_VERSION,
        "items": len(records),
        "model": client.model,
        "host": client.host,
        "month": month,
        **map_report,
        "digest_chars": len(digest),
    }
    (out_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report