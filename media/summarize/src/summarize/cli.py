"""summarize CLI: run | ping | models. JSON report to stdout, errors to stderr.

`run` does the whole month-scale job: per-item summaries (checkpointed,
resumable, concurrent) folded into one digest. Point SUMMARIZE_LLM_HOST at any
OpenAI-compatible server; the default is the LunarBeacon LiteLLM proxy.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Optional

from .client import ChatClient, LLMError
from .pipeline import DEFAULT_BATCH_CHARS, run, load_records


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="summarize",
        description="Batch-summarize a month of raw data into a digest via a"
        " configurable OpenAI-compatible endpoint.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("run", help="Map-reduce a JSONL/JSON input into summaries + digest.")
    pr.add_argument("input", help="Input file: JSONL or a JSON array of records.")
    pr.add_argument("--out-dir", required=True, help="Directory for summaries.jsonl, digest.md, report.json.")
    pr.add_argument("--month", help="Only records whose date key starts with YYYY-MM.")
    pr.add_argument("--id-key", default="id")
    pr.add_argument("--text-key", default="text")
    pr.add_argument("--date-key", default="date")
    pr.add_argument("--sentences", type=int, default=3, help="Max sentences per item summary.")
    pr.add_argument("--workers", type=int, default=4, help="Parallel requests (backend queues).")
    pr.add_argument("--instructions", default="", help="Extra instructions appended to the map prompt.")
    pr.add_argument("--batch-chars", type=int, default=None,
                    help="Char budget per reduce batch (default ~24k).")
    pr.add_argument("--host", help="Override SUMMARIZE_LLM_HOST.")
    pr.add_argument("--model", help="Override SUMMARIZE_LLM_MODEL.")

    sub.add_parser("ping", help="One tiny completion; prints model and latency.")

    sub.add_parser("models", help="List model ids the endpoint advertises.")

    args = p.parse_args(argv)
    try:
        if args.cmd == "run":
            if args.batch_chars is not None and args.batch_chars <= 0:
                raise ValueError(f"--batch-chars must be positive, got {args.batch_chars}")
            client = ChatClient(host=args.host, model=args.model)
            records = load_records(Path(args.input), id_key=args.id_key, text_key=args.text_key)
            report = run(
                records, client, Path(args.out_dir),
                id_key=args.id_key, text_key=args.text_key,
                date_key=args.date_key, month=args.month,
                sentences=args.sentences, extra_instructions=args.instructions,
                workers=args.workers,
                batch_chars=args.batch_chars if args.batch_chars is not None
                else DEFAULT_BATCH_CHARS,
            )
            print(json.dumps(report, indent=2))
            return 0
        if args.cmd == "ping":
            client = ChatClient()
            t0 = time.monotonic()
            reply = client.chat(
                "Reply with a single word.", "Say OK.", temperature=0.0,
            )
            print(json.dumps({
                "host": client.host, "model": client.model,
                "reply": reply, "latency_s": round(time.monotonic() - t0, 2),
            }))
            return 0
        client = ChatClient()
        print(json.dumps({"models": client.get_models()}))
        return 0
    except (LLMError, ValueError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())