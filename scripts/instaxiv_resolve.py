#!/usr/bin/env python3
"""Resolve InstaXiv story pages and generated header images for arXiv IDs.

InstaXiv indexes only a recent subset of arXiv. Probe /api/og/<id>/1 before
emitting a story link: 200 means indexed, 404 means it would be a dead end.

Output is one line per ID:
    <id>|<story-url>|<header-path>     indexed
    <id>|-|-                           not indexed

Stdlib only. Exit 0 even when nothing is indexed.
"""
from __future__ import annotations

import argparse
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

OG_URL = "https://instaxiv.com/api/og/{id}/1"
STORY_URL = "https://instaxiv.com/p/{id}"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def clean_id(raw: str) -> str | None:
    raw = raw.strip()
    raw = re.sub(r"^https?://arxiv\.org/(?:abs|pdf)/", "", raw)
    raw = raw.rstrip("/")
    raw = re.sub(r"v\d+$", "", raw)
    return raw if re.fullmatch(r"\d{4}\.\d{4,5}", raw) else None


def probe(arxiv_id: str, out_dir: Path) -> tuple[str, str] | None:
    request = urllib.request.Request(
        OG_URL.format(id=arxiv_id),
        headers={"User-Agent": "Hermes-Agent/1.0 (InstaXiv resolver)"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if response.status != 200:
                return None
            data = response.read()
    except urllib.error.HTTPError:
        return None
    except Exception:
        return None
    if not data.startswith(PNG_MAGIC):
        return None

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{arxiv_id}-header.png"
    tmp = target.with_suffix(".png.tmp")
    tmp.write_bytes(data)
    tmp.replace(target)
    return STORY_URL.format(id=arxiv_id), str(target)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", required=True, help="comma/space-separated arXiv IDs or URLs")
    parser.add_argument("--dir", type=Path, default=Path("/opt/data/cache/instaxiv"),
                        help="header image directory")
    args = parser.parse_args()

    raw_ids = [part for part in re.split(r"[,\s]+", args.ids) if part]
    seen: set[str] = set()
    for raw in raw_ids:
        arxiv_id = clean_id(raw)
        if not arxiv_id or arxiv_id in seen:
            continue
        seen.add(arxiv_id)
        hit = probe(arxiv_id, args.dir)
        if hit:
            print(f"{arxiv_id}|{hit[0]}|{hit[1]}")
        else:
            print(f"{arxiv_id}|-|-")
    return 0


if __name__ == "__main__":
    sys.exit(main())
