#!/usr/bin/env python3
"""Send an image to Signal through signal-cli JSON-RPC using a data URI.

Use when a native MEDIA:/path send fails because signal-cli cannot see the
Hermes container's filesystem. Stdlib only.
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import sys
import urllib.error
import urllib.request
from pathlib import Path

ENV_PATH = Path("/opt/data/.env")
DEFAULT_URL = "http://host.containers.internal:32000"


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument("--caption", default="")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--group", help="group ID, with or without 'group:' prefix")
    target.add_argument("--recipient", help="E.164 phone number")
    parser.add_argument("--env", type=Path, default=ENV_PATH)
    args = parser.parse_args()

    env = load_env(args.env) if args.env.is_file() else {}
    account = env.get("SIGNAL_ACCOUNT") or env.get("signal_account")
    http_url = env.get("SIGNAL_HTTP_URL") or env.get("signal_http_url") or DEFAULT_URL
    if not account:
        print("SIGNAL_ACCOUNT missing", file=sys.stderr)
        return 2
    if not args.image.is_file():
        print(f"image not found: {args.image}", file=sys.stderr)
        return 2

    mime = mimetypes.guess_type(args.image.name)[0] or "application/octet-stream"
    payload = base64.b64encode(args.image.read_bytes()).decode()
    data_uri = f"data:{mime};filename={args.image.name};base64,{payload}"

    params: dict[str, object] = {
        "account": account,
        "message": args.caption,
        "attachments": [data_uri],
    }
    if args.group:
        params["groupId"] = args.group[6:] if args.group.startswith("group:") else args.group
    else:
        params["recipient"] = [args.recipient]

    body = json.dumps({
        "jsonrpc": "2.0",
        "method": "send",
        "id": "signal-media-delivery",
        "params": params,
    }).encode()
    request = urllib.request.Request(
        http_url.rstrip("/") + "/api/v1/rpc",
        data=body,
        headers={"Content-Type": "application/json"},
    )

    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            reply = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}: {exc.read().decode()[:500]}", file=sys.stderr)
        return 1
    except Exception as exc:  # network, timeout, JSON
        print(f"send failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if reply.get("error"):
        print("signal error: " + json.dumps(reply["error"]), file=sys.stderr)
        return 1
    results = (reply.get("result") or {}).get("results") or []
    if not any(r.get("type") == "SUCCESS" for r in results):
        print(f"no SUCCESS result: {reply}", file=sys.stderr)
        return 1

    print(json.dumps(reply.get("result"), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
