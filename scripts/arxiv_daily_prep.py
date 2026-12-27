#!/usr/bin/env python3
"""Deterministic prep for the arXiv cs.CL daily digest.

Fetches the newest papers, dedups against shown_papers.json, selects up to 10,
and prints full metadata + abstracts for the LLM to summarize. The LLM must
not fetch, parse, or rewrite JSON itself.

Usage:
    arxiv_daily_prep.py [--max 10] [--fetch 20] [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

API = ("https://export.arxiv.org/api/query?search_query=cat:cs.CL"
       "&sortBy=submittedDate&sortOrder=descending&max_results={n}")
SHOWN = Path("/opt/data/skills/research/arxiv/references/shown_papers.json")
OUT_DIR = Path("/opt/data/cache/arxiv")
NS = {"a": "http://www.w3.org/2005/Atom"}


def fetch(n: int) -> bytes:
    last: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(API.format(n=n), headers={
                "User-Agent": "Hermes-Agent/1.0 (arxiv daily prep)"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                return resp.read()
        except Exception as exc:
            last = exc
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"arXiv API failed after 3 attempts: {last}")


def clean(raw: str) -> str:
    return re.sub(r"v\d+$", "", raw.rsplit("/abs/", 1)[-1].strip())


def parse(xml: bytes) -> list[dict]:
    root = ET.fromstring(xml)
    papers = []
    for entry in root.findall("a:entry", NS):
        title = " ".join((entry.findtext("a:title", "", NS) or "").split())
        summary = " ".join((entry.findtext("a:summary", "", NS) or "").split())
        published = (entry.findtext("a:published", "", NS) or "")[:10]
        authors = ", ".join(a.findtext("a:name", "", NS) or "" for a in entry.findall("a:author", NS))
        cats = ", ".join(c.get("term", "") for c in entry.findall("a:category", NS))
        raw_id = entry.findtext("a:id", "", NS) or ""
        arxiv_id = clean(raw_id)
        if arxiv_id:
            papers.append({"id": arxiv_id, "title": title, "authors": authors,
                           "published": published, "categories": cats,
                           "abstract": summary,
                           "url": f"https://arxiv.org/abs/{arxiv_id}"})
    return papers


def load_shown() -> dict[str, str]:
    try:
        return json.loads(SHOWN.read_text()).get("shown_papers", {})
    except Exception:
        return {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--max", type=int, default=10)
    ap.add_argument("--fetch", type=int, default=20)
    ap.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    args = ap.parse_args()

    try:
        papers = parse(fetch(args.fetch))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    shown = load_shown()
    new = [p for p in papers if p["id"] not in shown]
    selected = new[:args.max]
    if len(selected) < args.max:
        seen = sorted((p for p in papers if p["id"] in shown),
                      key=lambda p: shown.get(p["id"], ""), reverse=True)
        selected += [p for p in seen if p["id"] not in {s["id"] for s in selected}][:args.max - len(selected)]

    for p in selected:
        p["previously_featured"] = p["id"] in shown

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"selected-{args.date}.json"
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(selected, indent=2) + "\n")
    tmp.replace(out)

    print(f"DATE: {args.date}")
    print(f"COUNT: {len(selected)}")
    for i, p in enumerate(selected, 1):
        print(f"\nPAPER {i}")
        print(f"ID: {p['id']}")
        print(f"TITLE: {p['title']}")
        print(f"AUTHORS: {p['authors']}")
        print(f"PUBLISHED: {p['published']}")
        print(f"CATEGORIES: {p['categories']}")
        print(f"PREVIOUSLY_FEATURED: {'yes' if p['previously_featured'] else 'no'}")
        print(f"ABSTRACT: {p['abstract']}")
    print(f"\nJSON: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())