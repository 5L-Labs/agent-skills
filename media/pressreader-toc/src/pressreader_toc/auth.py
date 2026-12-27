"""PressReader authenticated access: bearer refresh, page keys, page images.

Auth chain (no user interaction once cookies are captured):
1. POST <auth_base>/initialize with the PDAuth/PDPAuth/Profile/AProfile cookies
   -> fresh bearerToken (~2h expiry) plus rotating tickets.
2. Subsequent refreshes POST <auth_base>/refresh with the saved tickets, so the
   long-lived cookies are only touched when the ticket chain is lost.

The bearer authenticates ingress.pressreader.com/services/* calls. Two hosts
behave differently towards clients:
- ft.pressreader.com (auth) and i.prcdn.co (page images) accept stdlib
  urllib requests.
- ingress.pressreader.com runs bot detection that blocks Python's TLS
  fingerprint even with identical headers (verified: curl passes, urllib 403s
  with the same bearer, cookies and headers). Authenticated ingress calls
  therefore go through the curl binary, which every supported platform has.

Page images come from the CDN and need a per-page ticket key; that key is
base64 and MUST be percent-encoded (a raw '+' decodes to a space server-side
and silently 403s), and the size parameter is ``width`` (not ``scale``).

State lives under the state dir (default ~/.pressreader, override with the
PRESSREADER_HOME env var): auth-state.json and auth-cookies.json, both 0600.
Secrets are never returned or logged by this module.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

from news_reader_base import load_dotenv

from .errors import UpstreamError

AUTH_BASE = "https://ft.pressreader.com/authentication/v1"
PAGE_KEYS_URL = (
    "https://ingress.pressreader.com/services/IssueInfo/GetPageKeys"
)
ARTICLES_URL = "https://ingress.pressreader.com/services/v1/articles/"
IMAGE_URL = "https://i.prcdn.co/img"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15"
)
_COOKIE_NAMES = ("PDAuth", "PDPAuth", "Profile", "AProfile")
_MAX_PAGE_WIDTH = 2400  # verified server limit; larger widths 403


def _state_dir(state_dir: Optional[Path] = None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    env = os.environ.get("PRESSREADER_HOME")
    return Path(env) if env else Path.home() / ".pressreader"


def token_expiry(token: str) -> int:
    """Unix expiry of a JWT bearer token; 0 when unparsable."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0


def _auth_headers(token: Optional[str] = None, cookie_str: str = "") -> dict:
    headers = {
        "Content-Type": "application/json",
        "Origin": "https://ft.pressreader.com",
        "Referer": "https://ft.pressreader.com/",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": _UA,
    }
    if cookie_str:
        headers["Cookie"] = cookie_str
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _cookie_string(state_dir: Path) -> str:
    path = state_dir / "auth-cookies.json"
    try:
        stored = json.loads(path.read_text())
    except (OSError, ValueError):
        return ""
    return "; ".join(
        f"{name}={stored[name]}" for name in _COOKIE_NAMES if name in stored
    )


def _post_json(url: str, body: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        raise UpstreamError(f"PressReader auth returned {e.code} for {url}") from e
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        raise UpstreamError(f"PressReader auth failed for {url}: {e}") from e


def _save(state_dir: Path, data: dict) -> str:
    state = {
        "bearerToken": data["bearerToken"],
        "tickets": data.get("tickets", []),
        "exp": token_expiry(data["bearerToken"]),
        "refreshed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    fd = os.open(state_dir / "auth-state.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    return state["bearerToken"]


def refresh(
    force: bool = False,
    *,
    auth_base: str = AUTH_BASE,
    state_dir: Optional[Path] = None,
    timeout: int = 30,
) -> str:
    """Return a valid bearer token, minting or refreshing one when needed."""
    home = _state_dir(state_dir)
    home.mkdir(parents=True, exist_ok=True)
    token = ""
    try:
        token = json.loads((home / "auth-state.json").read_text()).get("bearerToken", "")
    except (OSError, ValueError):
        pass
    if not force and token and token_expiry(token) - time.time() > 60:
        return token

    headers = _auth_headers(cookie_str=_cookie_string(home))
    tickets: list = []
    try:
        tickets = json.loads((home / "auth-state.json").read_text()).get("tickets") or []
    except (OSError, ValueError):
        pass
    if tickets:
        try:
            data = _post_json(
                f"{auth_base}/refresh",
                {"tickets": tickets, "language": "en"},
                headers,
                timeout,
            )
            if data.get("bearerToken"):
                return _save(home, data)
        except UpstreamError:
            pass  # expired/rotated tickets — fall back to cookie-based initialize
    data = _post_json(
        f"{auth_base}/initialize",
        {
            "tickets": [],
            "language": "en",
            "urlReferrer": "https://ft.pressreader.com/",
            "url": "https://ft.pressreader.com/",
        },
        headers,
        timeout,
    )
    if not data.get("bearerToken"):
        raise UpstreamError("PressReader initialize returned no bearerToken")
    return _save(home, data)


def _curl_json(url: str, headers: dict, timeout: int) -> Any:
    """Authenticated ingress calls: bot detection blocks Python's TLS
    fingerprint (verified against identical curl headers), so use curl."""
    flags = [x for h, v in headers.items() for x in ("-H", f"{h}: {v}")]
    r = subprocess.run(
        ["curl", "-s", "-m", str(timeout), "--fail-with-body", *flags, url],
        capture_output=True, text=True, timeout=timeout + 5,
    )
    if r.returncode != 0:
        detail = (r.stdout or r.stderr or "").strip()[:160]
        raise UpstreamError(f"PressReader ingress request failed for {url}: {detail}")
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise UpstreamError(f"Non-JSON response from ingress: {e}") from e


def page_keys(
    issue: str, *, state_dir: Optional[Path] = None, timeout: int = 30
) -> list:
    """Per-page ticket keys for an issue, via the authenticated ingress API."""
    token = refresh(state_dir=state_dir)
    url = f"{PAGE_KEYS_URL}?issue={urllib.parse.quote(issue)}&pageNumber=0&preview=true"
    headers = _auth_headers(token, cookie_str=_cookie_string(_state_dir(state_dir)))
    return _curl_json(url, headers, timeout)["PageKeys"]


def page_image(
    issue: str,
    page: int,
    *,
    width: int = 1600,
    out: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    timeout: int = 60,
) -> dict:
    """Fetch a full page scan; returns status info, never the bytes themselves."""
    if width > _MAX_PAGE_WIDTH:
        raise ValueError(f"width {width} exceeds the verified CDN limit {_MAX_PAGE_WIDTH}")
    keys = page_keys(issue, state_dir=state_dir)
    key = next((k["Key"] for k in keys if k.get("PageNumber") == page), None)
    if key is None:
        from .errors import NotFoundError

        raise NotFoundError(f"No page key for {issue} page {page}")
    encoded = urllib.parse.quote(key, safe="")
    url = f"{IMAGE_URL}?file={issue}&page={page}&width={width}&ticket={encoded}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _UA,
            "Referer": "https://ft.pressreader.com/",
        },
    )
    dest = Path(out) if out else Path("/tmp") / f"pr-{issue}-p{page}.jpg"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raise UpstreamError(f"PressReader image CDN returned {e.code} for page {page}") from e
    except urllib.error.URLError as e:
        raise UpstreamError(f"PressReader image CDN unreachable: {e}") from e
    dest.write_bytes(body)
    return {"path": str(dest), "bytes": len(body), "content_type": ctype, "width": width}


def fetch_articles(
    ids: str,
    *,
    fields: str = "3911",
    lang: str = "en",
    state_dir: Optional[Path] = None,
    timeout: int = 30,
) -> list:
    """Full article text for comma-separated PressReader article ids."""
    token = refresh(state_dir=state_dir)
    url = (
        f"{ARTICLES_URL}?ids={urllib.parse.quote(ids)}"
        f"&articleFields={fields}&lang={lang}&isHyphenated=true"
    )
    headers = _auth_headers(token, cookie_str=_cookie_string(_state_dir(state_dir)))
    return _curl_json(url, headers, timeout)