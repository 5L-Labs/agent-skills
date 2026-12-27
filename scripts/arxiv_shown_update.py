#!/usr/bin/env python3
"""Update the arXiv shown-papers cache without asking an LLM to edit JSON.

The daily digest used to rewrite shown_papers.json through an inline
python3 -c command. On a local model that turned into a giant tool call that
hit the output cap and looped. This script is the deterministic replacement.

Updates both the canonical repo copy and the skills mirror atomically, prunes
entries older than --retention-days, and verifies the IDs landed in both.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CANONICAL = Path("/opt/data/repos/agent-skills/research/arxiv/references/shown_papers.json")
MIRROR = Path("/opt/data/skills/research/arxiv/references/shown_papers.json")


def clean_id(raw: str) -> str | None:
    raw = raw.strip().rstrip("/")
    raw = re.sub(r"^https?://arxiv\.org/(?:abs|pdf)/", "", raw)
    raw = re.sub(r"v\d+$", "", raw)
    return raw if re.fullmatch(r"\d{4}\.\d{4,5}", raw) else None


def load(path: Path) -> dict:
    if path.is_file():
        return json.loads(path.read_text())
    return {"version": 1, "category": "cs.CL", "shown_papers": {}}


def write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", required=True, help="comma/space-separated displayed arXiv IDs")
    parser.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    parser.add_argument("--retention-days", type=int, default=30)
    parser.add_argument("--canonical", type=Path, default=CANONICAL)
    parser.add_argument("--mirror", type=Path, default=MIRROR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    ids = [i for i in (clean_id(x) for x in re.split(r"[,\s]+", args.ids) if x) if i]
    if not ids:
        print("no valid arXiv IDs", file=sys.stderr)
        return 2
    try:
        day = date.fromisoformat(args.date)
    except ValueError:
        print(f"invalid date: {args.date}", file=sys.stderr)
        return 2

    data = load(args.canonical if args.canonical.is_file() else args.mirror)
    shown = data.setdefault("shown_papers", {})
    cutoff = (day - timedelta(days=args.retention_days)).isoformat()
    before = len(shown)
    shown = {k: v for k, v in shown.items() if isinstance(v, str) and v >= cutoff}
    pruned = before - len(shown)
    for arxiv_id in ids:
        shown[arxiv_id] = day.isoformat()
    data["shown_papers"] = shown
    data["last_updated"] = day.isoformat()

    summary = {
        "date": day.isoformat(),
        "ids": ids,
        "before": before,
        "after": len(shown),
        "pruned": pruned,
        "dry_run": args.dry_run,
    }
    if args.dry_run:
        print(json.dumps(summary, sort_keys=True))
        return 0

    write_atomic(args.canonical, data)
    write_atomic(args.mirror, data)

    missing = []
    for path in (args.canonical, args.mirror):
        check = json.loads(path.read_text()).get("shown_papers", {})
        missing += [f"{path}:{i}" for i in ids if check.get(i) != day.isoformat()]
    if missing:
        print("verification failed: " + ", ".join(missing), file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())