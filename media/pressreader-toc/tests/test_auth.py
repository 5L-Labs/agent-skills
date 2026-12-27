"""Tests for auth.py — offline only: token expiry parsing, refresh chain,
image URL construction. All HTTP is mocked; no cookies or tokens are needed."""
from __future__ import annotations

import base64
import json
import time
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest

from pressreader_toc import auth
from pressreader_toc.errors import UpstreamError


def _jwt(exp: int) -> str:
    """Minimal unsigned JWT with the given exp claim."""

    def b64(o: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()

    return f"{b64({'alg': 'none'})}.{b64({'exp': exp})}."


# ---------------------------------------------------------------------------
# token_expiry

def test_token_expiry_parses_jwt():
    exp = int(time.time()) + 3600
    assert auth.token_expiry(_jwt(exp)) == exp


def test_token_expiry_garbage_is_zero():
    assert auth.token_expiry("not-a-jwt") == 0
    assert auth.token_expiry("") == 0


# ---------------------------------------------------------------------------
# refresh

def test_refresh_reuses_valid_token_without_network(tmp_path):
    exp = int(time.time()) + 7200
    (tmp_path / "auth-state.json").write_text(json.dumps({"bearerToken": _jwt(exp)}))
    with patch.object(auth.urllib.request, "urlopen") as mock_open:
        token = auth.refresh(state_dir=tmp_path)
    assert token == _jwt(exp)
    mock_open.assert_not_called()


def test_refresh_initialize_mints_token(tmp_path, monkeypatch):
    monkeypatch.delenv("PRESSREADER_HOME", raising=False)
    new_token = _jwt(int(time.time()) + 3600)
    (tmp_path / "auth-cookies.json").write_text(
        json.dumps({"PDAuth": "abc", "lng": "en", "Other": "skip-me"})
    )
    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(req)
        r = BytesIO(json.dumps({"bearerToken": new_token, "tickets": ["t1"]}).encode())
        r.headers = {"Content-Type": "application/json"}
        return r

    with patch.object(auth.urllib.request, "urlopen", fake_urlopen):
        token = auth.refresh(state_dir=tmp_path)
    assert token == new_token
    assert len(calls) == 1
    assert calls[0].full_url.endswith("/initialize")
    body = json.loads(calls[0].data)
    assert body["tickets"] == []
    # only the whitelisted cookie names travel
    assert "PDAuth=abc" in calls[0].headers["Cookie"]
    assert "Other=skip-me" not in calls[0].headers["Cookie"]
    # state saved 0600 with rotating tickets
    st = json.loads((tmp_path / "auth-state.json").read_text())
    assert st["tickets"] == ["t1"]
    assert (tmp_path / "auth-state.json").stat().st_mode & 0o777 == 0o600


def test_refresh_uses_saved_tickets_first(tmp_path):
    exp = int(time.time()) + 3600
    (tmp_path / "auth-state.json").write_text(
        json.dumps({"bearerToken": _jwt(int(time.time()) - 10), "tickets": ["t1", "t2"]})
    )
    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(req)
        r = BytesIO(json.dumps({"bearerToken": _jwt(exp), "tickets": ["t3"]}).encode())
        r.headers = {"Content-Type": "application/json"}
        return r

    with patch.object(auth.urllib.request, "urlopen", fake_urlopen):
        auth.refresh(state_dir=tmp_path)
    assert calls[0].full_url.endswith("/refresh")
    assert json.loads(calls[0].data)["tickets"] == ["t1", "t2"]


def test_refresh_initialize_failure_raises(tmp_path):
    def fake_urlopen(req, timeout=0):
        raise auth.urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, BytesIO(b"no"))

    with patch.object(auth.urllib.request, "urlopen", fake_urlopen):
        with pytest.raises(UpstreamError):
            auth.refresh(state_dir=tmp_path)


# ---------------------------------------------------------------------------
# page_image

def _keys():
    return [{"Key": "AAiV++//g+ao5KOSB/TE3Rg=", "PageNumber": 40},
            {"Key": "AKrYgXbrpLXbaFQdZOTPNR8=", "PageNumber": 1}]


def test_page_image_url_encodes_ticket_and_uses_width(tmp_path):
    requested = []

    def fake_urlopen(req, timeout=0):
        requested.append(req)
        r = BytesIO(b"jpegdata")
        r.headers = {"Content-Type": "image/jpeg"}
        return r

    with patch.object(auth, "page_keys", return_value=_keys()), \
         patch.object(auth.urllib.request, "urlopen", fake_urlopen):
        info = auth.page_image("v99e2026102400000000001001", 40, width=1600,
                               out=tmp_path / "p40.jpg", state_dir=tmp_path)
    url = requested[0].full_url
    # the regression that silently 403'd: '+' must not travel raw
    assert "%2B" in url and "+" not in url
    assert "width=1600" in url and "scale=" not in url
    assert "ticket=AAiV%2B%2B%2F%2Fg%2Bao5KOSB%2FTE3Rg%3D" in url
    assert info["bytes"] == 8 and info["content_type"] == "image/jpeg"
    assert (tmp_path / "p40.jpg").read_bytes() == b"jpegdata"


def test_page_image_rejects_overwide(tmp_path):
    with pytest.raises(ValueError):
        auth.page_image("v99e2026102400000000001001", 40, width=3600, state_dir=tmp_path)


def test_page_image_missing_page_raises(tmp_path):
    from pressreader_toc.errors import NotFoundError

    with patch.object(auth, "page_keys", return_value=_keys()):
        with pytest.raises(NotFoundError):
            auth.page_image("v99e2026102400000000001001", 99, state_dir=tmp_path)


def test_page_keys_uses_curl_with_cookies(tmp_path):
    """ingress.pressreader.com is bot-protected: calls must go through curl,
    carrying both the bearer and the whitelisted cookies."""
    (tmp_path / "auth-state.json").write_text(
        json.dumps({"bearerToken": _jwt(int(time.time()) + 7200)})
    )
    (tmp_path / "auth-cookies.json").write_text(
        json.dumps({"PDAuth": "c1", "lng": "en"})
    )
    calls = []

    def fake_curl(url, headers, timeout):
        calls.append((url, headers))
        return {"PageKeys": _keys()}

    with patch.object(auth, "_curl_json", fake_curl):
        keys = auth.page_keys("v99e2026122400000000001001", state_dir=tmp_path)
    assert len(keys) == 2
    url, headers = calls[0]
    assert headers["Authorization"].startswith("Bearer ")
    assert "PDAuth=c1" in headers["Cookie"] and "lng=en" not in headers["Cookie"]
    assert "issue=v99e2026122400000000001001" in url


def test_curl_json_http_error_raises(tmp_path):
    class R:
        returncode, stdout, stderr = 22, '{"error":"denied"}', ""

    with patch.object(auth.subprocess, "run", return_value=R()):
        with pytest.raises(UpstreamError):
            auth._curl_json("https://ingress.pressreader.com/x", {}, 5)


# ---------------------------------------------------------------------------
# fetch_articles

def test_fetch_articles_builds_query(tmp_path):
    calls = []

    def fake_curl(url, headers, timeout):
        calls.append((url, headers))
        return [{"Id": 1}]

    with patch.object(auth, "refresh", return_value="tok"), \
         patch.object(auth, "_curl_json", fake_curl):
        out = auth.fetch_articles("281633902377759,281651082246943", state_dir=tmp_path)
    assert out == [{"Id": 1}]
    url, headers = calls[0]
    assert "articleFields=3911" in url and "isHyphenated=true" in url
    assert headers["Authorization"] == "Bearer tok"


# ---------------------------------------------------------------------------
# state dir

def test_state_dir_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("PRESSREADER_HOME", str(tmp_path))
    assert auth._state_dir(None) == tmp_path
    assert auth._state_dir(Path("/x")) == Path("/x")


def test_missing_cookies_is_empty_string(tmp_path):
    assert auth._cookie_string(tmp_path) == ""