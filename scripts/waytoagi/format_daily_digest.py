#!/usr/bin/env python3
"""Format WaytoAGI daily full-content JSON into a phone-width Signal digest (plain text)."""
import json
import os
import re
import sys

OUT_DIR = os.environ.get("WAYTOAGI_OUT_DIR", "/opt/data/cache/waytoagi")
SRC = os.path.join(OUT_DIR, "wt_daily_full.json")
OUT = "/opt/data/cache/scratch/wt_digest.txt"
MAX = 1500
SUFFIX = " [...]"

BOILER = re.compile(r"^[📌🔗ㅤ\s]*(this article is a (repost|reprint)|本文为(转载|转发)).*$", re.I)
MARKER = re.compile(r"^[\U0001F300-\U0001FAFF\u200B\uFEFFㅤ]+\s*")


def fix_links(text: str) -> str:
    # Repair mangled "h[ttps://...](url)" leftovers BEFORE the generic pass:
    # the generic substitution consumes the brackets and leaves the URL twice.
    text = re.sub(r"h\s*\[(ttps?://[^\]\s]+)\]\((https?://[^)\s]+)\)",
                  lambda m: "h" + m.group(1), text)
    text = re.sub(r"h\s*\[(https?://[^\]\s]+)\]\((https?://[^)\s]+)\)",
                  lambda m: m.group(1), text)

    def repl(m):
        label, url = m.group(1).strip(), m.group(2).strip()
        if not label or label == url or "..." in label or label.lower().startswith("h["):
            return url
        return f"{label} ({url})"
    text = re.sub(r"\[([^\]]*)\]\((https?://[^)\s]+)\)", repl, text)
    text = text.replace("hhttp", "http")
    return text


def clean(body: str) -> str:
    body = fix_links(body)
    lines = []
    for ln in body.split("\n"):
        ln = ln.rstrip()
        ln = ln.replace("ㅤ", "").strip()
        if not ln:
            continue
        if BOILER.match(ln):
            continue
        ln = MARKER.sub("", ln).strip()
        ln = re.sub(r"^Original [Ll]ink:\s*", "Original link: ", ln)
        if ln:
            lines.append(ln)
    return "\n".join(lines)


def main():
    with open(SRC, encoding="utf-8") as f:
        d = json.load(f)
    items = [i for i in (d.get("items") or []) if i.get("type") != "image"]
    if not items:
        print("daily data not ready", file=sys.stderr)
        return 1
    months = {"1": "Jan", "2": "Feb", "3": "Mar", "4": "Apr", "5": "May", "6": "Jun",
              "7": "Jul", "8": "Aug", "9": "Sep", "10": "Oct", "11": "Nov", "12": "Dec"}

    def fmt_day(day: str) -> str:
        m = re.match(r"(\d+)\s*月\s*(\d+)\s*日", day or "")
        return f"{months.get(m.group(1), m.group(1))} {m.group(2)}" if m else (day or "")

    seen = []
    for i in items:
        day = fmt_day(i.get("day") or "")
        if day and day not in seen:
            seen.append(day)
    span = f"{seen[0]} – {seen[-1]}, 2026" if len(seen) > 1 else (f"{seen[0]}, 2026" if seen else "recent")

    # Only claim full translations when every item actually has a body. A
    # degraded handoff (or any content_error) means some entries are summary-only.
    full = sum(1 for i in items if (i.get("content_en") or "").strip())
    failed = sum(1 for i in items if i.get("content_error"))
    if d.get("content_degraded") or failed or full < len(items):
        coverage = f"full bodies for {full}/{len(items)}, summaries where bodies are unavailable"
    else:
        coverage = "full English translations"
    out = [f"WaytoAGI update log — {span} ({len(items)} articles, {coverage})", ""]
    for it in items:
        title = (it.get("title_en") or it.get("title") or "").strip()
        body = clean((it.get("content_en") or "").strip() or (it.get("summary_en") or "").strip())
        if len(body) > MAX:
            # Reserve room for the suffix; only break at a newline in the back
            # half of the window, otherwise a short early line discards the body.
            cut = body[:MAX - len(SUFFIX)]
            nl = cut.rfind("\n")
            body = (cut[:nl] if nl >= len(cut) // 2 else cut).rstrip() + SUFFIX
        out.append(f"• {title}")
        if body:
            out.append(body)
        url = (it.get("url") or "").strip()
        if url:
            out.append(f"Source: {url}")
        out.append("")
    txt = "\n".join(out).strip() + "\n"
    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(txt)
    sys.stdout.write(txt)


if __name__ == "__main__":
    sys.exit(main() or 0)
