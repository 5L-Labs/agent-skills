#!/usr/bin/env python3
"""Send the lead InstaXiv header image for today's arXiv digest to Signal.

Deterministic follow-up to arxiv-daily-papers. Reads the cached digest, finds
the first paper with an InstaXiv story, and sends its generated header PNG
through the data-URI Signal sender. Silent when there is nothing to send.

State file prevents a second send for the same date if the job is retried.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

CACHE = Path("/opt/data/cache/arxiv")
STATE = Path("/opt/data/state/instaxiv-digest.json")
LOG = Path("/opt/data/logs/instaxiv-digest.log")
RESOLVER = Path("/opt/data/scripts/instaxiv_resolve.py")
SENDER = Path("/opt/data/skills/media/signal-media-delivery/scripts/send_signal_image.py")
DEFAULT_TARGET = "academic Papers"


def log(line: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as fh:
        fh.write(f"{datetime.now(timezone.utc).isoformat()} {line}\n")


def wait_for_digest(path: Path, wait_s: int) -> bool:
    import time

    deadline = time.time() + wait_s
    while time.time() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return True
        time.sleep(30)
    return False


def resolve_group(target: str) -> str | None:
    proc = subprocess.run(["hermes", "send", "--list", "signal"],
                          capture_output=True, text=True, timeout=60)
    pattern = re.compile(r"^\s*signal:(.+?)\s+\[(group:[^\]]+)\]", re.MULTILINE)
    for name, group in pattern.findall(proc.stdout):
        if name.strip() == target:
            return group
    return None


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    parser.add_argument("--digest", type=Path)
    parser.add_argument("--target", default=DEFAULT_TARGET)
    parser.add_argument("--wait", type=int, default=900)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if args.digest:
        digest_path = args.digest
    else:
        year, month, day = args.date.split("-")
        digest_path = CACHE / year / month / day / "formatted-digest.txt"

    if not wait_for_digest(digest_path, args.wait):
        log(f"{args.date} no digest at {digest_path}; skipped")
        return 0

    text = digest_path.read_text()
    ids = list(dict.fromkeys(re.findall(r"(?:\(|/abs/)(\d{4}\.\d{4,5})", text)))
    if not ids:
        log(f"{args.date} no arXiv IDs in digest; skipped")
        return 0

    state = load_state()
    if state.get(args.date):
        if args.verbose:
            print(f"already sent for {args.date}: {state[args.date]}")
        return 0

    resolve = subprocess.run(
        [sys.executable, str(RESOLVER), "--ids", ",".join(ids),
         "--dir", "/opt/data/cache/instaxiv"],
        capture_output=True, text=True, timeout=600,
    )
    if resolve.returncode != 0:
        log(f"{args.date} resolver failed: {resolve.stderr[:300]}")
        return 1

    hits = []
    for line in resolve.stdout.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[1] != "-" and Path(parts[2]).is_file():
            hits.append({"id": parts[0], "story": parts[1], "header": parts[2]})
    if not hits:
        log(f"{args.date} no InstaXiv coverage across {len(ids)} IDs; skipped")
        return 0

    lead = hits[0]
    match = re.search(r"\[([^\]]+)\]\(https://arxiv\.org/abs/" + re.escape(lead["id"]) + r"\)", text)
    if not match:
        match = re.search(r"\*\*(.+?)\*\*\s*\(" + re.escape(lead["id"]) + r"\)", text)
    title = match.group(1).strip() if match else f"arXiv {lead['id']}"
    caption = f"{title} — {lead['story']}"

    group = resolve_group(args.target)
    if not group:
        log(f"{args.date} signal target not found: {args.target}")
        return 1

    if args.dry_run:
        print(json.dumps({"group": group, "caption": caption, "header": lead["header"]}, indent=2))
        return 0

    send = subprocess.run(
        [sys.executable, str(SENDER), "--image", lead["header"],
         "--caption", caption, "--group", group],
        capture_output=True, text=True, timeout=180,
    )
    if send.returncode != 0:
        log(f"{args.date} send failed: {send.stderr[:300]}")
        return 1

    state[args.date] = {"id": lead["id"], "story": lead["story"],
                        "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    save_state(state)
    log(f"{args.date} sent {lead['id']} {lead['header']}")
    if args.verbose:
        print(send.stdout.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
