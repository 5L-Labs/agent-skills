# ArXiv Digest Workflows

Custom digest workflows for the arxiv skill. These are environment-specific and
not part of the upstream skill.

---

## Ad-Hoc Paper List Workflow

When the user provides a specific list of arXiv papers (IDs, URLs, or titles)
instead of asking for daily discovery, use this workflow:

### Step 1: Parse the input
Extract arXiv IDs from the user's input. Handle:
- Full URLs: `https://arxiv.org/abs/2402.03300` → `2402.03300`
- Versioned IDs: `2402.03300v1` → `2402.03300` (keep the full versioned ID as
  `version read` for the archive row — never discard it before archiving)
- Comma or newline-separated lists.

### Step 2: Fetch metadata for specific IDs
Use the arXiv API `id_list` parameter to fetch all papers in one request (max
50 IDs per request):

```bash
curl -s "https://export.arxiv.org/api/query?id_list=2402.03300,2401.12345" | python3 -c "
import sys, xml.etree.ElementTree as ET
ns = {'a': 'http://www.w3.org/2005/Atom'}
root = ET.parse(sys.stdin).getroot()
papers = []
for entry in root.findall('a:entry', ns):
    title = entry.find('a:title', ns).text.strip().replace('\n', ' ')
    versioned_id = entry.find('a:id', ns).text.strip().split('/abs/')[-1]
    arxiv_id = versioned_id.split('v')[0]
    published = entry.find('a:published', ns).text[:10]
    authors = ', '.join(a.find('a:name', ns).text for a in entry.findall('a:author', ns))
    summary = entry.find('a:summary', ns).text.strip()
    cats = ', '.join(c.get('term') for c in entry.findall('a:category', ns))
    papers.append({'id': arxiv_id, 'version_read': versioned_id, 'title': title, 'authors': authors, 'published': published, 'summary': summary, 'categories': cats})
    print(f'PAPER|{arxiv_id}|{versioned_id}||{title}||{authors}||{published}||{summary}||{cats}')
"
```

### Step 3: Popularity, Themes, and Jargon
- Fetch Semantic Scholar citation metrics for each paper (skip if published
  <48h ago to avoid rate limits). If a count cannot be fetched, record it as
  `unavailable (YYYY-MM-DD)` — never treat an unavailable count as `0`.
- Classify each paper using the `unified-digest-themes` skill taxonomy.
- Decode jargon using the `jargon` skill (respecting saturation filters and
  per-digest deduplication).

### Step 4: Format output
Format identically to the daily digest, but use a custom header:
"Ad-Hoc arXiv Digest — [N] Papers". Group by theme, include citation counts,
jargon notes, and a raw links section at the end.

### Step 5: Archive the analysis to paper pile — BEFORE sending
The digest is NOT delivered until the pile is written and verified.
Append to `/opt/data/references/paper-pile.md` (running list for recall/mining/novelty clustering):
- One row per analyzed paper: `# | added date | ID (no version) | version read | short title | cluster (C1-) | venue/status | one-line claim | primary numbers | link`; use the `version read` value preserved in Step 2 (with its `vN` suffix), not the stripped ID
- Never fabricate citation counts; when unavailable record as "unavailable (date)"
- Update the cluster tally (counts per `C1-` cluster in the Novelty section) for each archived paper
- Update the pattern log (Novelty / pattern log section) when the clustering story changes
- Verify with `grep` that every row landed BEFORE composing the delivery message
- If the pile write fails, do NOT deliver the digest; retry the append and tell the user the digest is held because archiving failed
- Destroy no data: the pile file lives in `/opt/data/references/` (outside the skills tree, survives nightly rebuilds)

Order of operations is firm: fetch → metadata → citations → jargon/registry → format → **pile
archive + grep-verify** → deliver to user. A digest sent without its rows in the pile is a
delivered-but-lost analysis; treat that as a bug worth a follow-up append.

---

## Daily Digest Workflow with Dedup

For cron-driven daily digests, avoid repeating papers across days using a
cache file at `research/arxiv/references/shown_papers.json`.

**Cache format:**
```json
{
  "version": 1,
  "category": "cs.CL",
  "shown_papers": {
    "2605.30334": "2026-06-13",
    "2605.28819": "2026-05-28"
  }
}
```

Each entry maps arXiv ID (version-stripped) → date first shown.

**Workflow:**

### Step 0: Load cache
```bash
cat /opt/data/skills/research/arxiv/references/shown_papers.json
```
If missing, treat as empty `{"shown_papers": {}}`.

### Step 1: Fetch papers (wide window)
Pull 20 papers instead of 10 to have headroom after dedup:
```bash
curl -s "https://export.arxiv.org/api/query?search_query=cat:cs.CL&sortBy=submittedDate&sortOrder=descending&max_results=20"
```
Strip version suffixes from IDs (2605.28819v1 → 2605.28819).

### Step 2: Dedup against cache
Split fetched papers into:
- **New**: arXiv IDs not in `shown_papers`
- **Seen**: arXiv IDs already in `shown_papers`

Target: display 10 papers total.

| New count | Behavior |
|-----------|----------|
| ≥10 | Show 10 newest new papers |
| 1–9 | Show all new papers + fill remaining slots with most recent seen papers, each marked `(previously featured)` |
| 0 | Show header "No new papers submitted today. Recently featured:" + 10 most recent from cache, all marked `(previously featured)` |

If zero new papers, consider marking the entire digest delivery as
low-priority or skip if the channel has sufficient other content.

### Step 3: Update cache
After displaying papers, add all newly-shown papers to `shown_papers` with
today's date. Write to the consumption directory only:
```
/opt/data/skills/research/arxiv/references/shown_papers.json
```

### Step 4: Prune stale entries
Remove cache entries older than 30 days to keep the file small.

---

## Deterministic Prep and Dedup

The digest must not ask the model to fetch XML or rewrite JSON. A local model
will try to inline the whole cache into a `python3 -c` call, hit its output cap,
and loop on blocked heredocs.

- `scripts/arxiv_daily_prep.py` fetches the 20 newest cs.CL papers, strips
  versions, drops IDs already in `shown_papers.json`, selects up to 10, fills
  with recent seen papers marked `PREVIOUSLY_FEATURED`, and prints full
  metadata + abstracts. Run it once; do not fetch or parse anything else.
- `scripts/arxiv_shown_update.py --ids <displayed IDs>` updates both the
  canonical repo copy and the skills mirror atomically, prunes entries older
  than 30 days, and verifies each ID landed. Run it only after the digest text
  is composed.
- Never use `python3 -c`, heredocs, or inline JSON in the cron prompt. The
  model should only summarize the prep script's output.

## InstaXiv Story Links and Generated Headers

InstaXiv renders a subset of recent arXiv papers as slide stories with generated
header images. The index is small and recent-only — never assume coverage.

- Story page: `https://instaxiv.com/p/<arxiv-id>`
- Flow feed anchored at a story: `https://instaxiv.com/flow?id=<arxiv-id>`
- Generated header PNG: `https://instaxiv.com/api/og/<arxiv-id>/<slide>` (slide 1..N, ~300 KB)
- Feed/summary JSON: `https://instaxiv.com/api/feed`

### Resolve before linking

`scripts/instaxiv_resolve.py --ids <id,id,...>` probes `/api/og/<id>/1`,
downloads indexed headers to `/opt/data/cache/instaxiv/`, and prints one line
per ID:

```
2612.06167|https://instaxiv.com/p/2612.06167|/opt/data/cache/instaxiv/2612.06167-header.png
2612.07866|-|-
```

Append `Story: <url>` only for lines with a URL. A `404` means the paper is not
indexed and `/p/<id>` redirects to the homepage, so a story link would be a
dead end. Never infer coverage from a paper's date or topic.

### Digest integration

- `arxiv-daily-papers` runs the resolver after selecting papers and appends
  resolved story links to each entry.
- `arxiv-instaxiv-image` (`no_agent`, Mon/Thu 08:12 UTC) reads the cached
  digest, resolves the IDs, and sends the lead indexed paper's header to Signal
  through `signal-media-delivery`. One image per digest; state in
  `/opt/data/state/instaxiv-digest.json` prevents duplicate sends.
- Discord gets the story links but not the image. Signal gets both.
- Native `MEDIA:/path` still fails when signal-cli lives outside the Hermes
  mount namespace. The follow-up job uses the data-URI sender from the
  `signal-media-delivery` skill instead.

