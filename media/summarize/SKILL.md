---
name: summarize
description: Month-scale batch summarization — checkpointed map-reduce over JSONL/JSON records into one digest, via any OpenAI-compatible endpoint (default LunarBeacon LiteLLM, model qwen4). Use instead of ad-hoc model calls in any thread or pipeline.
version: 0.1.0
author: Nick Lange
license: Apache-2.0
metadata:
  hermes:
    tags: [summarize, digest, llm, batch, pipeline]
    related_skills: [unified-digest-themes, pressreader-toc, ft-reader]
---

# summarize

Batch-summarize a month (or any batch) of raw records through a configurable
LLM endpoint, instead of an agent improvising model calls inline. All threads
and pipelines should route summarization through this skill.

## When to Use

- "Summarize this month of picks / issues / articles" — feed the records as JSONL.
- Any recurring digest job where the model endpoint may move (laptop, LunarBeacon, cloud).
- Long jobs that must survive interruption: every step is checkpointed and re-runs skip completed work.

## Setup

```sh
cd media/summarize && python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

## Configuration (env, all optional)

| Variable | Default | Purpose |
|---|---|---|
| `SUMMARIZE_LLM_HOST` | `http://192.168.100.10:8000` | OpenAI-compatible endpoint (LunarBeacon LiteLLM; the native router is `:1235`) |
| `SUMMARIZE_LLM_MODEL` | `qwen4` | Model id (works with or without the `openai/` prefix on LiteLLM) |
| `SUMMARIZE_LLM_API_KEY` | *(none)* | Sent as `Authorization: Bearer` when the endpoint needs one |
| `SUMMARIZE_TIMEOUT_MS` | `120000` | Per-request timeout |
| `SUMMARIZE_MAX_TOKENS` | `2048` | Per-response cap; a truncated response is an error, not silent loss |
| `SUMMARIZE_MAX_RETRIES` | `2` | Retries on 5xx/network with exponential backoff (chat completions — `run` and `ping` — only; `models` makes a single request) |

## Commands

### `summarize ping`

One tiny completion; prints host, model, reply, latency. Sanity-check the endpoint first.

### `summarize models`

List model ids the endpoint advertises.

### `summarize run <input> --out-dir DIR [options]`

Input: JSONL or a JSON array of records — at minimum `{"id": ..., "text": ...}`;
other fields are carried alongside each item for downstream use but are not
written to `summaries.jsonl` or the digest. Options: `--month YYYY-MM` (filter
on the `date` key), `--id-key/--text-key/--date-key`, `--sentences N` (per-item
summary length, default 3), `--instructions "..."` (extra map-prompt
instructions), `--workers N` (default 4; the backend queues), `--batch-chars`
(reduce batch budget, default ~24k), `--host/--model` (override env).

What it produces in `--out-dir`:

- `summaries.jsonl` — one line per record (`id`, `text_sha`, `model`, `prompt_sha`, `summary`); appended live, so re-runs only summarize what is missing
- `reduce-*.txt` — intermediate fold files, reused on resume
- `digest.md` — the final digest
- `report.json` — `{items, summarized, cached, model, host, month, digest_chars}`

Example — one month of Life & Arts entries from the pressreader cache:

```sh
python3 - <<'EOF' > /tmp/dec.jsonl
import json, glob, os
for f in sorted(glob.glob(os.path.expanduser('~/.pressreader/issues/v99e-2026-12-*.json'))):
    d = json.load(open(f))
    for e in d['entries']:
        if e['bucket'] == 'life-arts':
            print(json.dumps({'id': e['Uid'], 'date': f.split('v99e-')[1][:10],
                              'text': f"{e.get('title','')}. {e.get('byline','')}. {e.get('text','')}"}))
EOF
.venv/bin/summarize run /tmp/dec.jsonl --out-dir /tmp/dec-digest --month 2026-12
```

## Notes

- Summaries are keyed by `(id, text_sha, model, prompt_sha)` — changing the
  model or instructions re-summarizes; identical inputs are never re-billed.
- Reduce batches that cannot merge (parts exceed half the batch budget) fail
  loudly with "did not converge" — raise `--batch-chars` rather than let it loop.
- Be a good neighbor on the shared endpoint: keep `--workers` modest; llama.cpp
  queues concurrent requests on one resident model.
- The agent itself should not summarize raw data inline when a month-scale job
  is involved — emit records, run this skill, read `digest.md`.
