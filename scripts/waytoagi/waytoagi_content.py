#!/usr/bin/env python3
"""Fetch and translate FULL article content for WaytoAGI digest items.

Reads flat WaytoAGI JSON (from `waytoagi update-log --flatten`) on stdin. For every
item with a Feishu `url`, this script:
  1. Fetches the article's guest-SSR HTML (cached by URL, long TTL).
  2. Renders the article body as text, PRESERVING external (non-Feishu) hyperlinks
     as markdown `[label](url)` — the reader's default render drops them.
  3. Batch-translates the full body to English via a local OpenAI-compatible
     endpoint (default qwen3.8-27b-instruct-mtp-d3), keeping the markdown link labels.
  4. Attaches `content_zh` / `content_en` to each item.
  5. Caches both raw article text and translation by URL so re-runs are instant.

Hyperlink policy: external (non-Feishu) links are preserved; internal Feishu doc
mentions are rendered as their title (text) since they're cross-refs within the wiki.

Usage:
    waytoagi update-log --flatten | python3 scripts/waytoagi/waytoagi_content.py > out.json

Env:
    WAYTOAGI_TRANSLATE_HOST  default http://192.168.100.10:11434
    WAYTOAGI_TRANSLATE_MODEL default qwen3.8-27b-instruct-mtp-d3
    WAYTOAGI_READER_DIR     reader deployment root (contains src/waytoagi_reader)
    WAYTOAGI_CONTENT_CACHE   default $XDG_CACHE_HOME/waytoagi-content
    WAYTOAGI_BATCH_CHARS     default 32000 (zh chars per translation batch; model ctx 64k)
    WAYTOAGI_MAX_ARTICLES    default 0 = unlimited
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

from translation_common import post_translation

_SYSTEM_PROMPT = (
    "You are a precise Chinese-to-English translator. Translate the full article "
    "faithfully. Keep every markdown hyperlink intact exactly as written, e.g. "
    "[label](url). Preserve product names, numbers, and URLs. Return only the "
    "translated text."
)

_ZH_RE = re.compile(r"[\u4e00-\u9fff]")
_FEISHU_HOSTS = ("waytoagi.feishu.cn", "feishu.cn", "larksuite.com")
# attrib run regex — same as reader's blocks.py
_RUN_RE = re.compile(r"((?:\*[0-9a-z]+)+)\+([0-9a-z]+)")


# ── block rendering with hyperlink preservation ────────────────────────────

def render_content_runs(b):
    """Like blocks.render_runs but ALSO emits external `link` attribs as
    {'type':'link','url':...,'label':chunk}. Internal Feishu mentions render as
    their title (plain text)."""
    data = b.get("data") or {}
    t = data.get("text")
    if not isinstance(t, dict):
        return []
    apool = (t.get("apool") or {}).get("numToAttrib") or {}
    iat = t.get("initialAttributedTexts") or {}
    attribs = (iat.get("attribs") or {}).get("0", "")
    raw = (iat.get("text") or {}).get("0", "")
    out = []
    pos = 0
    for m in _RUN_RE.finditer(attribs):
        keys = re.findall(r"\*([0-9a-z]+)", m.group(1))
        length = int(m.group(2), 36)
        chunk = raw[pos:pos + length]
        pos += length
        link_url = None
        mention_title = None
        for k in keys:
            attrib = apool.get(k)
            if not attrib:
                continue
            kind = attrib[0]
            val = attrib[1] if len(attrib) > 1 else None
            if kind == "link" and isinstance(val, str):
                link_url = val
            elif kind == "inline-component" and val:
                try:
                    comp = json.loads(val)
                except (json.JSONDecodeError, TypeError):
                    comp = None
                if comp and comp.get("type") == "mention_doc":
                    mention_title = ((comp.get("data") or {}).get("title") or "").strip()
        if link_url and not _is_feishu(link_url):
            out.append({"type": "link", "url": link_url, "label": chunk})
        elif mention_title:
            out.append(mention_title)
        else:
            out.append(chunk)
    if pos < len(raw):
        out.append(raw[pos:])
    return out


def _is_feishu(url: str) -> bool:
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in _FEISHU_HOSTS)


def render_article_text(b):
    """Render a text/bullet block to a string with external links as [label](url)."""
    parts = []
    for p in render_content_runs(b):
        if isinstance(p, dict) and p.get("type") == "link":
            label = (p.get("label") or p.get("url") or "").strip()
            parts.append(f"[{label}]({p['url']})" if label else p["url"])
        elif isinstance(p, dict):
            parts.append(str(p.get("label") or ""))
        else:
            parts.append(str(p))
    return "".join(parts).strip()


# ── article fetch + render ─────────────────────────────────────────────────

def reader_root() -> Path:
    """Locate the reader deployment that owns `waytoagi_reader` (once)."""
    override = os.environ.get("WAYTOAGI_READER_DIR")
    if override:
        root = Path(override).expanduser().resolve()
        if not (root / "src" / "waytoagi_reader" / "bootstrap.py").is_file():
            raise RuntimeError(
                f"WAYTOAGI_READER_DIR={root} has no src/waytoagi_reader/bootstrap.py")
        return root
    here = Path(__file__).resolve()
    candidates = (
        here.parents[1],  # invoked from the reader skill's own scripts/ dir
        here.parents[2] / "media" / "waytoagi-reader",  # repo copy
        Path("/opt/data/repos/agent-skills/media/waytoagi-reader"),
    )
    for root in candidates:
        if (root / "src" / "waytoagi_reader" / "bootstrap.py").is_file():
            return root.resolve()
    raise RuntimeError(
        "Cannot locate waytoagi_reader; set WAYTOAGI_READER_DIR to the reader deployment root")


_READER_MODULES = None


def _reader_modules():
    """Import the reader modules once, with its src on sys.path exactly once."""
    global _READER_MODULES
    if _READER_MODULES is None:
        src = str(reader_root() / "src")
        if src not in sys.path:
            sys.path.insert(0, src)
        from waytoagi_reader import bootstrap, cache as reader_cache, client
        _READER_MODULES = (bootstrap, reader_cache, client)
    return _READER_MODULES


def fetch_blocks(url: str, *, use_cache=True):
    """Fetch + extract blocks for one article (cached by URL). Returns dict."""
    bootstrap, reader_cache, client = _reader_modules()
    res = reader_cache.cached_fetch(
        url, fetcher=client.fetch_html,
        mode="read+write" if use_cache else "no", ttl=7 * 24 * 3600)
    return bootstrap.extract_blocks(res.body)


class IncompleteRenderError(RuntimeError):
    """The SSR payload was truncated: a referenced child block is absent."""


def render_page_body(blocks: dict) -> str:
    """Render the page's content blocks in order. Drop the page root block itself.

    A missing child is a truncated payload, not an empty paragraph: raise so the
    caller's fresh-fetch retry can obtain a complete article instead of caching
    a partial one as if it were the whole body.
    """
    page_id = None
    for bid, b in blocks.items():
        if (b.get("data") or {}).get("type") == "page":
            page_id = bid
            break
    if not page_id:
        return ""
    order = (blocks[page_id].get("data") or {}).get("children") or []
    # walk depth-first, collecting text/bullet/quote/heading blocks
    out = []
    seen = set()
    missing = []

    def walk(cid, depth=0):
        if cid not in blocks:
            # Feishu sometimes serves a TRUNCATED SSR payload. Record it: the
            # caller must refetch, and a permanently truncated article must fail
            # rather than be cached as a complete body.
            missing.append(cid)
            return
        if cid in seen:
            return
        seen.add(cid)
        b = blocks[cid]
        d = b.get("data") or {}
        # Text-bearing code, ordered lists, table cells, etc. use the same
        # attributed-text contract; containers are traversed even without text.
        s = render_article_text(b)
        if s:
            out.append(s)
        for kid in (d.get("children") or []):
            walk(kid, depth + 1)

    for cid in order:
        walk(cid)
    if missing:
        raise IncompleteRenderError(
            f"SSR payload missing {len(missing)} child block(s): {', '.join(missing[:5])}")
    return "\n\n".join(out)


# ── translation (reuse batch logic, char-budget batching) ─────────────────

def _needs_translation(s: str) -> bool:
    return bool(s) and bool(_ZH_RE.search(s))


def _batch_chars() -> int:
    budget = int(os.environ.get("WAYTOAGI_BATCH_CHARS", "32000"))
    if budget <= 0:
        raise ValueError("WAYTOAGI_BATCH_CHARS must be positive")
    return budget


def _post(host, model, lines, timeout, max_tokens=16000):
    return post_translation(host, model, _SYSTEM_PROMPT, lines, timeout, max_tokens)


_MIN_SPLIT_CHARS = 1000


def _translate_chunk(host, model, chunk, timeout, depth=0):
    """Translate one chunk; split and retry with a smaller budget if capped."""
    budget = max(2000, 16000 // (2 ** depth))
    lines = [f"[0] {chunk}"]
    for attempt in range(3):
        try:
            raw = _post(host, model, lines, timeout=300, max_tokens=budget)
            # strip a leading [0] marker if present, keep the whole body
            m = re.match(r"\s*\[0\]\s*(.+)$", raw, re.DOTALL)
            translated = m.group(1).strip() if m else raw.strip()
            if not translated or translated == "[0]":
                raise ValueError("Empty article translation")
            return translated
        except Exception as e:
            msg = str(e)
            capped = ("Incomplete translation" in msg or "context length" in msg
                      or "max_tokens" in msg)
            if capped and len(chunk) > _MIN_SPLIT_CHARS:
                mid = len(chunk) // 2
                boundary = max(chunk.rfind("\n\n", 0, mid), chunk.rfind("\n", 0, mid))
                if boundary >= len(chunk) // 4:
                    mid = boundary + 1
                print(f"[warn] translation output capped at {budget} tokens; "
                      f"splitting {len(chunk)}-char chunk", file=sys.stderr)
                return "\n\n".join(
                    _translate_chunk(host, model, part, timeout, depth + 1)
                    for part in (chunk[:mid], chunk[mid:]))
            print(f"[warn] content chunk attempt {attempt+1} failed: {e}", file=sys.stderr)
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError("Article translation chunk failed after retries")


def _translate_text(host, model, text):
    """Translate one article body, splitting into char-budget chunks to fit
    the model's output window. Returns English string."""
    if not _needs_translation(text):
        return text
    batch_chars = _batch_chars()
    # Prefer paragraph/word boundaries, but also bound a single oversized block.
    # Keep every source character, including separators, in exactly one chunk.
    chunks = []
    while text:
        end = min(len(text), batch_chars)
        if end < len(text):
            boundary = max(text.rfind("\n", 0, end), text.rfind(" ", 0, end))
            if boundary >= 0:
                end = boundary + 1
            # Never introduce a broken markdown link at a chunk boundary.
            for link in re.finditer(r"\[[^\n]*?\]\([^\s]*\)", text):
                if link.start() < end < link.end():
                    if link.end() - link.start() > batch_chars:
                        raise ValueError("Markdown link exceeds --batch-chars; increase the budget")
                    end = link.start() or link.end()
                    break
        chunks.append(text[:end])
        text = text[end:]
    out = []
    for c in chunks:
        if c.strip():
            out.append(_translate_chunk(host, model, c, timeout=300))
    return "\n\n".join(out)


def _content_cache_dir() -> Path:
    base = os.environ.get("WAYTOAGI_CONTENT_CACHE")
    if base:
        return Path(base)
    xdg = os.environ.get("XDG_CACHE_HOME")
    root = Path(xdg) if xdg else Path.home() / ".cache"
    return root / "waytoagi-content"


def _content_cache_path(url: str, lang: str) -> Path:
    key = hashlib.sha256(url.encode()).hexdigest()
    return _content_cache_dir() / "v2" / lang / f"{key}.txt"


def _translation_key(url, source, host, model):
    return json.dumps([url, source, host.rstrip('/'), model, _SYSTEM_PROMPT, _batch_chars()], ensure_ascii=False)


def _cache_get(url, lang):
    p = _content_cache_path(url, lang)
    try:
        if time.time() - p.stat().st_mtime >= 7 * 24 * 3600:
            return None
        text = p.read_text(encoding="utf-8")
        return text if text.strip() else None
    except Exception:
        return None


def _cache_put(url, lang, text):
    p = _content_cache_path(url, lang)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)


# ── main ───────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default=os.environ.get("WAYTOAGI_TRANSLATE_HOST", "http://192.168.100.10:11434"))
    ap.add_argument("--model", default=os.environ.get("WAYTOAGI_TRANSLATE_MODEL", "qwen3.8-27b-instruct-mtp-d3"))
    ap.add_argument("--no-cache", action="store_true", help="Bypass content + translation cache")
    ap.add_argument("--batch-chars", type=int, default=None,
                    help="Max source chars per translation batch (default env WAYTOAGI_BATCH_CHARS or 32000).")
    ap.add_argument("--limit", type=int, default=int(os.environ.get("WAYTOAGI_MAX_ARTICLES", "0")),
                    help="Max articles to fetch+translate (0 = all). Useful for dry runs.")
    args = ap.parse_args(argv)

    if args.limit < 0 or (args.batch_chars is not None and args.batch_chars <= 0):
        ap.error("--limit must be nonnegative and --batch-chars positive")
    if args.batch_chars is not None:
        os.environ["WAYTOAGI_BATCH_CHARS"] = str(args.batch_chars)
    _batch_chars()

    try:
        doc = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        print(f"[err] bad JSON on stdin: {e}", file=sys.stderr)
        return 2

    items = doc.get("items", [])
    # Input siblings have no provenance; only our versioned cache is trusted.
    # Clear them for EVERY item before the URL/limit checks, so a re-run over
    # enriched input cannot count stale bodies for skipped items as usable.
    for it in items:
        it.pop("content_en", None)
        it.pop("content_zh", None)
        it.pop("content_error", None)
    fetched = 0
    failed = 0
    for it in items:
        url = it.get("url")
        if not url:
            continue
        if args.limit and fetched >= args.limit:
            # Mark intentional skips so the pipeline validator does not raise
            # "Missing content" and discard the bodies that did finish.
            it["content_error"] = f"beyond the article limit ({args.limit})"
            continue
        fetched += 1
        last_err = None
        for attempt in (1, 2):
            fresh = attempt == 2  # 2nd attempt refetches: SSR payloads are sometimes served truncated
            try:
                zh = None if (args.no_cache or fresh) else _cache_get(url, "zh")
                if zh is None:
                    blocks = fetch_blocks(url, use_cache=not (args.no_cache or fresh))
                    zh = render_page_body(blocks)
                    if not args.no_cache and zh:
                        _cache_put(url, "zh", zh)
                if not zh or not zh.strip():
                    raise ValueError("Article has no renderable body")
                key = _translation_key(url, zh, args.host, args.model)
                en = _cache_get(key, "en") if not args.no_cache else None
                if en is None:
                    en = _translate_text(args.host, args.model, zh)
                    if not en or not en.strip():
                        raise ValueError("Article has no translated body")
                    if not args.no_cache and en:
                        _cache_put(key, "en", en)
                it["content_zh"] = zh
                it["content_en"] = en
                print(f"[info] fetched+translated {url} ({len(zh)}zh chars -> {len(en)}en)", file=sys.stderr)
                last_err = None
                break
            except Exception as e:
                last_err = e
                if attempt == 1:
                    print(f"[warn] content attempt 1 failed for {url}, refetching: {type(e).__name__}: {e}", file=sys.stderr)
        if last_err is not None:
            # Degrade, don't die: one bad article must not abort the whole digest.
            # The item keeps title_en/summary_en, which the delivery job falls
            # back to; content_error records why the body is missing.
            failed += 1
            it["content_error"] = f"{type(last_err).__name__}: {last_err}"
            print(f"[warn] content failed for {url}: {type(last_err).__name__}: {last_err}", file=sys.stderr)

    json.dump(doc, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    usable = sum(1 for it in items if it.get("content_en"))
    if fetched and not usable:
        print(f"[err] content: all {fetched} article(s) failed — nothing usable", file=sys.stderr)
        return 1
    if failed:
        print(f"[warn] content: {failed}/{fetched} article(s) failed; continuing with {usable} usable", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
