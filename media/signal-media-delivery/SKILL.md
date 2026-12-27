---
name: signal-media-delivery
description: Use when sending images to Signal. Data-URI fallback.
version: 1.0.0
author: Hermes Agent 01
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [signal, media, attachments, images, rpc]
---

# Signal Media Delivery

Send an image or file to a Signal chat when the normal `MEDIA:/path` route is
not enough. The usual failure is a container boundary: signal-cli runs in a
different mount namespace from Hermes, so a path Hermes can read does not exist
on the daemon's filesystem.

## When to use

- A `MEDIA:/absolute/path` send fails with `AttachmentInvalidException`,
  `No such file or directory`, or the image never appears in the chat.
- You need a deterministic, verifiable image send for a digest or POC.
- A file lives under `/opt/data/...` but signal-cli cannot see that mount.

Try native `MEDIA:` first when the path is known to be shared. Fall back to the
data-URI RPC below when it fails — do not conclude Signal cannot send images.

## Procedure

1. Get the account and daemon URL from `/opt/data/.env` (`SIGNAL_ACCOUNT`,
   `SIGNAL_HTTP_URL`). Never print the account number.
2. Get the target: `group:<base64>` or a `+E164` recipient. Strip `group:`
   before sending; signal-cli wants the bare base64 group ID.
3. Send with the packaged script:

```bash
python3 scripts/send_signal_image.py \
  --image /opt/data/shared/instaxiv/header.png \
  --caption "Story: https://instaxiv.com/p/2612.06167" \
  --group "4qMp..."
# or --recipient "+15551234567"
```

The script base64-encodes the file as
`data:<mime>;filename=<name>;base64,<payload>` and POSTs a JSON-RPC `send` to
`<SIGNAL_HTTP_URL>/api/v1/rpc` with `attachments: [data_uri]`.

4. Verify the response body, not the HTTP status. Success looks like:

```json
{"jsonrpc":"2.0","result":{"timestamp":...,"results":[{"type":"SUCCESS"}]}}
```

Exit non-zero if `error` is present or no result has `type: SUCCESS`.

## Pitfalls

- **HTTP 200 is not success.** JSON-RPC errors arrive inside a 200 body with an
  `error` object; parse `result.results[].type`.
- **Paths are per-namespace.** signal-cli can read only its own mounts. A host
  path guessed from `/proc/self/mountinfo` may also be outside its namespace;
  data URI avoids the guess entirely.
- **Do not strip `data:` at the first comma.** Base64 payloads contain no
  newlines; use the whole string.
- Signal caps a message at 32 attachments and applies an attachment token
  bucket. Send one image per message for digests.
- The RPC send bypasses the Hermes adapter, so the delivered message is not
  mirrored into the agent transcript. That is acceptable for a POC; say so.

## Files

- `scripts/send_signal_image.py` — stdlib-only sender with explicit success
  verification.
