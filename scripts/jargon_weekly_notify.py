#!/usr/bin/env python3
"""jargon-weekly-notify: deterministic weekly jargon digest (no_agent cron).

Posts the week's NEW jargon terms (first_seen within the last 7 days) to the
Signal "Weekly Updates" group, with meanings at all three complexity levels and
a per-source frequency breakdown from the registry's seen_in history.

Signal-friendly by construction: terms are ranked by how often they were actually
seen, the post is capped at DEFAULT_MAX_TERMS (the rest stay in the registry and
are named in one trailing line), and anything still over SIGNAL_CHUNK is split
into numbered messages so Signal never truncates it.

Usage: jargon_weekly_notify.py [--dry-run] [--self-test] [--max-terms N]
                               [--def-chars N] [--force] [--target SIGNAL_TARGET]

Silent (empty stdout) when there are no new terms for the week. State kept in
/opt/data/references/jargon-weekly-posted.json keyed by ISO year-week so a
week is posted exactly once.

Usage: jargon_weekly_notify.py [--dry-run] [--self-test]
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

REGISTRY_PATHS = [
    "/opt/data/references/jargon-registry.json",
    "/opt/data/skills/research/jargon/references/jargon-registry.json",
    "/opt/data/repos/agent-skills/research/jargon/references/jargon-registry.json",
]
STATE_PATH = "/opt/data/references/jargon-weekly-posted.json"
SIGNAL_TARGET = "signal:Weekly AI Updates"
WINDOW_DAYS = 7

LEVEL_LABELS = {"kindergarten": "ELI5", "high-school": "School", "doctor": "PhD"}
SOURCE_LABELS = {
    "arxiv": "arXiv",
    "ai-news": "AI-news",
    "xdigest": "X digest",
    "x": "X",
    "hn-brief": "HN",
    "hn": "HN",
    "waytoagi": "WaytoAGI",
    "smol-ai": "AI-news",
}

# Signal-friendly delivery. A week can hold 90+ terms (~12 KB), which arrives as a
# wall of text or gets truncated, so the post is ranked by how often each term
# actually appeared and capped; anything left out is named in one line and stays
# queryable in the registry.
SIGNAL_CHUNK = 1600        # per-message budget, same as the HN brief's Signal path
DEFAULT_MAX_TERMS = 0      # no cap: every new term is posted; set --max-terms N to trim
DEFAULT_DEF_CHARS = 0      # 0 = full definition, never clipped (the post carries the real text)


def atomic_write(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def load_json(paths, required, what):
    for p in paths:
        if os.path.exists(p):
            with open(p) as f:
                return json.load(f)
    if required:
        print(f"ERROR: {what} not found at any of {paths}", file=sys.stderr)
        raise SystemExit(1)
    return None


def week_key():
    d = datetime.now(timezone.utc)
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def source_count(seen_in):
    """Count seen_in entries per source bucket."""
    counts = {}
    for entry in seen_in or []:
        src = entry.split(":", 1)[0]
        counts[src] = counts.get(src, 0) + 1
    return counts


def term_frequency(entry):
    """How often the term was actually seen across all sources, this week included."""
    return sum(source_count(entry.get("seen_in")).values())


def select_terms(terms, registry, limit):
    """Rank by real-world frequency, newest first on ties, then apply the cap.

    Returns (chosen, omitted). The ranking is a delivery decision only — the
    registry keeps every term, so dropping the tail from the post loses nothing.
    """
    ranked = sorted(
        terms,
        key=lambda t: (term_frequency(registry.get(t, {})),
                       registry.get(t, {}).get("first_seen", ""),
                       t.lower()),
        reverse=True,
    )
    if limit and limit > 0:
        return ranked[:limit], ranked[limit:]
    return ranked, []


def split_text(text, limit=SIGNAL_CHUNK):
    """Split on line boundaries into messages that fit the Signal budget."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur.rstrip())
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if not cur:
            cur = line
        elif len(cur) + 1 + len(line) > limit:
            parts.append(cur.rstrip())
            cur = line
        else:
            cur += "\n" + line
    if cur.strip():
        parts.append(cur.rstrip())
    return parts


# ── local model: big-idea synthesis (qwen3.8) + gloss triage (openjev) ────────
LLM_BASE = os.environ.get("JARGON_LLM_BASE", "http://host.containers.internal:1235/v1")
LLM_MODEL = os.environ.get("JARGON_LLM_MODEL", "qwen3.8")
DECISION_MODEL = os.environ.get("JARGON_DECISION_MODEL", "openjev")
WIKI_API = "https://en.wikipedia.org/w/api.php"


def _post_json(url, payload, timeout=900):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _get_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "jargon-weekly/1.0 (+hermes-agent)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def wiki_anchor(query):
    """Resolve a topic to (title, url) via Wikipedia's search API.

    Returns (None, None) rather than guessing: the model proposes the query, the
    API owns the link.
    """
    try:
        d = _get_json(f"{WIKI_API}?action=query&list=search&format=json&srlimit=1"
                      f"&srsearch={urllib.parse.quote(query)}")
        hits = (d.get("query") or {}).get("search") or []
        if not hits:
            return None, None
        title = hits[0]["title"]
        return title, "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))
    except Exception:  # noqa: BLE001 — a missing anchor must never break the post
        return None, None


# Field-level articles are exactly what "one level more specific" excludes.
FIELD_LEVEL = {
    "machine learning", "artificial intelligence", "cryptography", "computer security",
    "computing", "computer science", "complexity theory", "computational complexity theory",
    "transformer (deep learning)", "deep learning", "artificial neural network",
    "post-quantum cryptography", "general-purpose computing on graphics processing units",
    "quantum computing", "large language model",
}


def _too_generic(title, area):
    """True when the resolved article is the field itself rather than a concept below it."""
    if not title:
        return True
    t = title.strip().lower()
    if t in FIELD_LEVEL:
        return True
    a = (area or "").strip().lower()
    return bool(a) and (t == a or a in t or t in a)


def gloss_needed(pairs):
    """Ask the decision model which terms need a plain-language gloss.

    One batched call to /v1/systemone: a choice question per term, each naming
    its own term in `instructions` (the state is shared, so the term cannot be
    inferred from it). Returns {term: eli5_text} for the terms judged HARD.
    """
    questions = {}
    for term, definition in pairs:
        questions[term] = {
            "type": "choice",
            "instructions": f"Term: {term}. Definition: {definition}",
            "criteria": {
                "HARD": ("The term names a mechanism, standard, product code or technique whose meaning "
                         "a reader cannot recover from the name itself — a gloss is required."),
                "EASY": ("The name or expansion already tells a technical reader what the thing is "
                         "(a self-describing acronym or a plain descriptive name), so the full "
                         "definition alone conveys it and a gloss would be redundant."),
            },
        }
    out = _post_json(f"{LLM_BASE}/systemone",
                     {"model": DECISION_MODEL, "state": {"task": "jargon gloss triage"},
                      "questions": questions}, timeout=300)
    return {t: a for t, a in (out.get("answers") or {}).items() if a.get("choice") == "HARD"}


def big_ideas(terms, registry, model=None, max_areas=4):
    """Group the week's terms by registry theme; one PhD-precision paragraph each.

    Deterministic grouping, model-written prose, Wikipedia-resolved anchors, and
    a hard failure path: any problem returns [] so the digest still posts.
    """
    groups = {}
    for t in terms:
        e = registry.get(t, {})
        area = (e.get("theme") or e.get("sub_theme") or "").strip() or "Other"
        groups.setdefault(area, []).append(t)
    if not groups:
        return []
    ranked = sorted(groups.items(), key=lambda kv: -len(kv[1]))[:max_areas]
    payload = [
        {"area": area,
         "terms": [{"term": t,
                    "definition": ((registry.get(t, {}).get("plainspeak") or {}).get("doctor")
                                   or registry.get(t, {}).get("plainspeak", {}).get("high-school", "")
                                   or "")}
                   for t in ts]}
        for area, ts in ranked
    ]
    system = (
        "You open a weekly AI-jargon digest for a technical reader. For each area you get "
        "the terms new this week and their full definitions. Write 2-3 sentences at PhD "
        "precision saying what this area is actually converging on — the shared technical "
        "idea, not a tour of each term. No hedging, no 'this week', no bullet lists.\n\n"
        "Then anchor it: give a Wikipedia search query for the SPECIFIC concept the "
        "paragraph is about — the technique, standard or system, one level below the field "
        "name. Never the field itself. Examples of the required specificity: "
        "'Lattice-based cryptography' not 'Post-quantum cryptography'; "
        "'Mixture of experts' not 'Transformer (deep learning)'; "
        "'Model compression' not 'Machine learning'; "
        "'Formal verification' not 'Computer science'. "
        "Also give 'wiki_alt': the next narrower or sibling candidate, in case the first "
        "resolves to a field-level article.\n"
        'Return strict JSON only: [{"area": str, "idea": str, "wiki": str, "wiki_alt": str}]'
    )
    try:
        raw = llm_chat(system, json.dumps(payload, ensure_ascii=False), model=model)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: big-idea synthesis unavailable ({type(exc).__name__}: {exc}); "
              f"posting terms only", file=sys.stderr)
        return []
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", text, re.S)
        if not m:
            print("WARNING: could not parse the synthesis JSON; posting terms only",
                  file=sys.stderr)
            return []
        try:
            items = json.loads(m.group(0))
        except json.JSONDecodeError:
            print("WARNING: could not parse the synthesis JSON; posting terms only",
                  file=sys.stderr)
            return []
    ideas = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            # a valid JSON list can still contain null/strings; skip them rather
            # than letting item.get() abort the whole post
            continue
        area = str(item.get("area", "")).strip()
        idea = re.sub(r"\s+", " ", str(item.get("idea", ""))).strip()
        wiki = str(item.get("wiki", "")).strip()
        wiki_alt = str(item.get("wiki_alt", "")).strip()
        if not (area and idea):
            continue
        title, link = wiki_anchor(wiki or area)
        if _too_generic(title, area) and wiki_alt:
            alt_title, alt_link = wiki_anchor(wiki_alt)
            if alt_title and not _too_generic(alt_title, area):
                title, link = alt_title, alt_link
        ideas.append((area, idea, [link] if link else []))
    return ideas


def llm_chat(system, user, model=None, timeout=900):
    d = _post_json(f"{LLM_BASE}/chat/completions", {
        "model": model or LLM_MODEL,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": 0.2,
        "max_tokens": 1400,
    }, timeout=timeout)
    return d["choices"][0]["message"].get("content") or ""


def area_of(registry, term):
    e = registry.get(term, {})
    return (e.get("theme") or e.get("sub_theme") or "").strip() or "Other"


def term_lines(t, registry, gloss, def_chars):
    entry = registry.get(t, {})
    pp = entry.get("plainspeak") or {}
    out = [f"• {t} (from {entry.get('source_level', 'doctor')}-level sources)"]
    if gloss and t in gloss:
        out.append(f"  ELI5: {gloss[t]}")
    d = re.sub(r"\s+", " ", (pp.get("doctor") or pp.get("high-school")
                            or pp.get("kindergarten") or "")).strip()
    if d:
        if def_chars and len(d) > def_chars:
            if def_chars <= 3:
                d = d[:def_chars]
            else:
                d = d[:def_chars - 3].rstrip(" ,;:—-") + "..."
        out.append(f"  {d}")
    c = source_count(entry.get("seen_in"))
    if c:
        out.append("  seen in: " + ", ".join(
            f"{SOURCE_LABELS.get(s, s)} ×{n}" for s, n in sorted(c.items())))
    out.append(f"  first seen: {entry.get('first_seen', '?')}")
    out.append("")
    return out


def render(terms, registry, ideas, gloss, omitted=0, def_chars=DEFAULT_DEF_CHARS,
           total_terms=None, limit=SIGNAL_CHUNK):
    """Pack the post into (message, label) units, splitting on theme boundaries.

    Message 1 is the overview: the week's shape plus the big ideas. After that,
    one theme per message; a theme is split only when it alone exceeds a message,
    and the split is labelled "area (i/n)". So no message ever ends mid-definition
    and every message is about one thing.
    """
    by_area = {}
    for t in terms:
        by_area.setdefault(area_of(registry, t), []).append(t)
    ranked = sorted(by_area.items(), key=lambda kv: -len(kv[1]))

    head = ["Weekly AI updates — new jargon seen across this week's feeds:", ""]
    shown = len(terms)
    total = total_terms or shown
    areas = ", ".join(f"{a} ({len(ts)})" for a, ts in ranked)
    if total != shown:
        head.append(f"{total} new terms this week — showing {shown} across "
                    f"{len(by_area)} areas: {areas}")
    else:
        head.append(f"{total} new terms across {len(by_area)} areas: {areas}")
    head.append("")
    if ideas:
        head.append("THE BIG IDEAS")
        head.append("")
        for area, idea, links in ideas:
            head.append(f"• {area}: {idea}")
            for link in links:
                head.append(f"  more: {link}")
            head.append("")
    head_pieces = split_text("\n".join(head).rstrip(), limit)
    units = [(piece, [("overview" if len(head_pieces) == 1 else f"overview ({i}/{len(head_pieces)})")])
             for i, piece in enumerate(head_pieces, 1)]

    for area, ts in ranked:
        body = []
        for t in ts:
            body += term_lines(t, registry, gloss, def_chars)
        # Reserve room for the "[i/n] <area> (i/n)" header the sender prepends,
        # otherwise a full-budget chunk overflows the transport by exactly the
        # header length.
        reserve = 64
        pieces = split_text("\n".join(body).rstrip(), max(limit - reserve, 400))
        short = area if len(area) <= 40 else area[:37] + "..."
        for i, piece in enumerate(pieces, 1):
            label = short if len(pieces) == 1 else f"{short} ({i}/{len(pieces)})"
            units.append((piece, [label]))

    if omitted:
        units.append((f"…and {omitted} more new term(s) this week — in the registry "
                      f"if you want them.", ["wrap-up"]))
    return units


def _record_partial(week, sent, total, target):
    """Persist chunk progress.

    Without this, a failure on chunk 7 of 18 leaves the group holding six
    messages while no posted-state exists — so the retry re-sends all six.
    Recording progress lets the retry resume at the first undelivered chunk.
    """
    st = {}
    try:
        with open(STATE_PATH) as f:
            st = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass
    st["partial"] = {"week": week, "sent": sent, "total": total, "target": target}
    atomic_write(STATE_PATH, st)


def send_signal(units, dry, target=SIGNAL_TARGET, start_at=0, week=None):
    n = len(units)
    total = sum(len(u[0]) for u in units)
    if dry:
        print(f"[dry-run] {n} message(s), {total} chars to {target}")
        for i, (text, areas) in enumerate(units, 1):
            print(f"\n--- [{i}/{n}] {' + '.join(areas)} · {len(text)} chars ---")
            print(text)
        return True
    for i, (text, areas) in enumerate(units, 1):
        if i <= start_at:
            continue
        body = text if n == 1 else f"[{i}/{n}] {' + '.join(areas)}\n{text}"
        cmd = ["hermes", "send", "--to", target, "--", body]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            print(f"ERROR: hermes send failed rc={r.returncode} on chunk {i}/{n}: "
                  f"{r.stderr[:300]}", file=sys.stderr)
            return False
        if week:
            _record_partial(week, i, n, target)
        if n > 1:
            time.sleep(1.0)
    return True


def main():
    dry = "--dry-run" in sys.argv
    self_test = "--self-test" in sys.argv
    max_terms = int(os.environ.get("JARGON_MAX_TERMS", DEFAULT_MAX_TERMS))
    def_chars = int(os.environ.get("JARGON_DEF_CHARS", DEFAULT_DEF_CHARS))
    for i, a in enumerate(sys.argv):
        if a == "--max-terms" and i + 1 < len(sys.argv):
            max_terms = int(sys.argv[i + 1])
        elif a.startswith("--max-terms="):
            max_terms = int(a.split("=", 1)[1])
        elif a == "--def-chars" and i + 1 < len(sys.argv):
            def_chars = int(sys.argv[i + 1])
        elif a.startswith("--def-chars="):
            def_chars = int(a.split("=", 1)[1])
    if max_terms < 0:
        sys.exit("jargon-weekly-notify: --max-terms must be 0 (no cap) or a positive "
                 "count — a negative value would silently post every term")
    if def_chars and def_chars < 20:
        sys.exit(f"jargon-weekly-notify: --def-chars must be 0 (no clipping) or at least "
                 f"20; got {def_chars} (below 20 the ellipsis alone eats the budget)")
    force = "--force" in sys.argv
    no_ideas = "--no-ideas" in sys.argv
    ideas_model = os.environ.get("JARGON_IDEAS_MODEL", LLM_MODEL)
    for i, a in enumerate(sys.argv):
        if a == "--ideas-model" and i + 1 < len(sys.argv):
            ideas_model = sys.argv[i + 1]
        elif a.startswith("--ideas-model="):
            ideas_model = a.split("=", 1)[1]
    target = SIGNAL_TARGET
    for i, a in enumerate(sys.argv):
        if a == "--target" and i + 1 < len(sys.argv):
            target = sys.argv[i + 1]
        elif a.startswith("--target="):
            target = a.split("=", 1)[1]

    registry = load_json(REGISTRY_PATHS, True, "jargon registry")
    terms = registry.get("terms", {})

    state = {}
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH) as f:
                state = json.load(f)
        except Exception:
            state = {}
    posted_weeks = set(state.get("posted_weeks", []))

    wk = week_key()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)) \
        .strftime("%Y-%m-%d")

    new_terms = []
    if wk in posted_weeks and not dry and not self_test and not force:
        # Already posted for this ISO week: stay silent, so a re-run (manual
        # trigger, catch-up, retry) can never double-post the same week. A
        # --dry-run still renders, so the post can be inspected any time.
        sys.exit(0)
    if force and wk in posted_weeks:
        print(f"FORCED: {wk} is already marked posted; sending anyway to {target}",
              file=sys.stderr)
    for t, e in sorted(terms.items(), key=lambda kv: kv[1].get("first_seen", "")):
        fs = e.get("first_seen", "")
        if fs >= cutoff:
            new_terms.append((t, e))

    if self_test:
        # Synthesize: pretend the 3 newest registry terms are new this week
        newest = sorted(terms.items(), key=lambda kv: kv[1].get("first_seen", ""))[-3:]
        fake = dict(newest)
        chosen, omitted = select_terms(list(fake), terms, 2)
        assert len(chosen) == 2 and len(omitted) == 1, "cap should keep 2 and omit 1"
        units = render(chosen, terms, ideas=[], gloss={t: "auto gloss" for t in chosen},
                       omitted=1)
        joined = "\n".join(u[0] for u in units)
        assert "• " in joined and "ELI5" in joined and "seen in" in joined
        assert all(len(u[0]) <= SIGNAL_CHUNK for u in units), "a unit overflowed the budget"
        assert any(a == ["wrap-up"] for _, a in units), "omitted line missing"
        # Chunking must actually split, and every chunk must fit the budget even
        # after the sender's "[i/n] label" header.
        long_text = "\n".join("x" * 200 for _ in range(60))
        parts = split_text(long_text, SIGNAL_CHUNK)
        assert len(parts) > 1, "split_text did not split a body that exceeds the limit"
        assert all(len(p) <= SIGNAL_CHUNK for p in parts), "a split chunk exceeded the limit"
        assert "\n".join(parts).replace("\n", "") == long_text.replace("\n", ""), \
            "split_text lost content"
        print("[self-test] render OK:", len(units), "unit(s)")
        print("\n---\n".join(u[0] for u in units)[:600])
        print("[self-test] cap + theme packing OK")
        print("[self-test] PASS")
        sys.exit(0)

    if not new_terms:
        # silent
        sys.exit(0)

    chosen, omitted = select_terms([t for t, _ in new_terms], terms, max_terms)

    # Gloss triage: openjev decides which of these actually need a plain-language
    # line. Failure is non-fatal — the post goes out without ELI5 lines rather
    # than inventing them or dying.
    pairs = []
    for t in chosen:
        pp = terms.get(t, {}).get("plainspeak") or {}
        d = pp.get("doctor") or pp.get("high-school") or ""
        pairs.append((t, re.sub(r"\s+", " ", d).strip()))
    gloss = {}
    try:
        for t in gloss_needed(pairs):
            g = ((terms.get(t, {}).get("plainspeak") or {}).get("kindergarten") or "").strip()
            if g:
                gloss[t] = re.sub(r"\s+", " ", g)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: gloss triage unavailable ({type(exc).__name__}: {exc}); "
              f"posting without ELI5 lines", file=sys.stderr)

    # Theming: the local model writes the big-idea paragraphs over ALL of the
    # week's terms, not just the ones detailed below.
    ideas = [] if no_ideas else big_ideas([t for t, _ in new_terms], terms, model=ideas_model)

    units = render(chosen, terms, ideas=ideas, gloss=gloss, omitted=len(omitted),
                   def_chars=def_chars, total_terms=len(new_terms))

    # Resume a partially delivered week instead of re-sending what landed.
    partial = state.get("partial") or {}
    start_at = 0
    if (not dry and partial.get("week") == wk and partial.get("target") == target
            and partial.get("total") == len(units) and partial.get("sent")):
        start_at = int(partial["sent"])
        print(f"RESUME: {wk} already delivered {start_at}/{len(units)} chunk(s) to "
              f"{target}; continuing at {start_at + 1}", file=sys.stderr)

    if not send_signal(units, dry, target, start_at=start_at, week=wk):
        sys.exit(1)

    if dry:
        print(f"jargon-weekly-notify: DRY RUN — would post {len(units)} message(s) "
              f"covering {len(chosen)} of {len(new_terms)} new term(s) for {wk}; "
              f"nothing was sent and no state was written")
        return

    if target == SIGNAL_TARGET:
        posted_weeks.add(wk)
        atomic_write(STATE_PATH, {"posted_weeks": sorted(posted_weeks)})
    else:
        # A run at another target (a test group, a DM) must not consume the week
        # for the production group, or that group never receives the digest.
        print(f"NOTE: posted {wk} to {target}, not the production group; the week is "
              f"left unmarked so {SIGNAL_TARGET} still gets it", file=sys.stderr)

    tail = (f" (top {max_terms} by frequency; {len(omitted)} more kept in the registry)"
            if omitted else "")
    print(f"jargon-weekly-notify: posted {len(chosen)} of {len(new_terms)} new term(s) "
          f"for {wk} in {len(units)} message(s){tail}")


if __name__ == "__main__":
    main()
