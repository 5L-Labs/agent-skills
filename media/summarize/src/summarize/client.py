"""OpenAI-compatible chat client for batch summarization. Stdlib-only.

Works against any server exposing /v1/chat/completions — the LunarBeacon
llama.cpp router (:1235), a LiteLLM proxy (:8000), vLLM, etc.

Transport note: requests go over urllib, but when the OS blocks Python's
sockets (e.g. macOS silently denies Local Network permission with
EHOSTUNREACH, or a bot filter blocks the TLS fingerprint) the client falls
back to the curl binary for the rest of the session.

Config via env:
- SUMMARIZE_LLM_HOST (default http://192.168.100.10:8000 — LunarBeacon LiteLLM)
- SUMMARIZE_LLM_MODEL (default qwen4)
- SUMMARIZE_LLM_API_KEY (optional; sent as Bearer when set)
- SUMMARIZE_TIMEOUT_MS (default 120000; long generations need headroom)
- SUMMARIZE_MAX_TOKENS (default 2048 per response)
- SUMMARIZE_MAX_RETRIES (default 2, exponential backoff on 5xx/network)
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

_BACKOFF_BASE_SEC = 0.5


class LLMError(RuntimeError):
    pass


class _CurlHTTPError(Exception):
    code = 0


def _model_ids(body: object, host: str) -> list:
    """Extract model ids from a /v1/models body, normalizing bad shapes."""
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise LLMError(f"{host} /v1/models response is malformed")
    return [m.get("id") for m in body["data"] if isinstance(m, dict)]


class ChatClient:
    name = "openai_compat"

    def __init__(
        self,
        *,
        host: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
        max_tokens: int | None = None,
        max_retries: int | None = None,
    ):
        self.host = (
            host
            or os.environ.get("SUMMARIZE_LLM_HOST", "http://192.168.100.10:8000")
        ).rstrip("/")
        self.model = model or os.environ.get("SUMMARIZE_LLM_MODEL", "qwen4")
        self.api_key = api_key or os.environ.get("SUMMARIZE_LLM_API_KEY") or ""
        timeout_ms = int(os.environ.get("SUMMARIZE_TIMEOUT_MS", "120000"))
        self.timeout = timeout if timeout is not None else timeout_ms / 1000.0
        self.max_tokens = (
            max_tokens if max_tokens is not None
            else int(os.environ.get("SUMMARIZE_MAX_TOKENS", "2048"))
        )
        self.max_retries = (
            max_retries
            if max_retries is not None
            else int(os.environ.get("SUMMARIZE_MAX_RETRIES", "2"))
        )
        if self.max_tokens <= 0:
            raise ValueError("SUMMARIZE_MAX_TOKENS must be positive")
        if not self.host.startswith(("http://", "https://")):
            raise ValueError(f"Invalid SUMMARIZE_LLM_HOST: {self.host}")
        self._use_curl = False  # flips on when the OS blocks Python's sockets

    def get_models(self) -> list:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            req = urllib.request.Request(f"{self.host}/v1/models", headers=headers)
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310
                return _model_ids(json.loads(resp.read()), self.host)
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:200].decode("utf-8", "ignore")
            raise LLMError(f"{self.host} returned {exc.code}: {detail}") from exc
        except OSError:
            body = self._curl("GET", f"{self.host}/v1/models", None, headers)
            return _model_ids(body, self.host)

    def chat(self, system: str, user: str, *, temperature: float = 0.2) -> str:
        """One completion; returns the assistant text. Raises LLMError on failure."""
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        body = self._post_with_retry(f"{self.host}/v1/chat/completions", payload)
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMError(f"{self.host} response has no usable choice")
        choice = choices[0]
        content = (choice.get("message") or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            raise LLMError(f"{self.host} response has no text")
        if choice.get("finish_reason") == "length":
            raise LLMError(
                "response truncated by max_tokens — raise SUMMARIZE_MAX_TOKENS"
                f" (currently {self.max_tokens})"
            )
        return content.strip()

    def _post_with_retry(self, url: str, payload: dict) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            body: dict | None = None
            if not self._use_curl:
                try:
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310
                        raw = resp.read()
                    try:
                        body = json.loads(raw)
                    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                        raise LLMError(
                            f"{self.host} returned non-JSON on a 2xx: {raw[:120]!r}"
                        ) from exc
                    if not isinstance(body, dict):
                        raise LLMError(
                            f"{self.host} returned a non-object body: {str(body)[:120]}"
                        )
                except urllib.error.HTTPError as exc:
                    detail = exc.read()[:200].decode("utf-8", "ignore")
                    last = LLMError(f"{self.host} returned {exc.code}: {detail}")
                    if not 500 <= exc.code < 600:
                        raise last from exc
                except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                    last = LLMError(f"{self.host} unreachable: {exc}")
                    # OS-level socket blocks (macOS Local Network denial, TLS
                    # fingerprint filters) surface as EHOSTUNREACH/EPERM —
                    # those never heal on retry, so switch transports once.
                    if isinstance(getattr(exc, "reason", None), OSError):
                        self._use_curl = True
            else:
                try:
                    body = self._curl("POST", url, payload, headers)
                except _CurlHTTPError as exc:
                    last = LLMError(str(exc))
                    # code 0 = transport failure (no HTTP status at all);
                    # 5xx = server error. Both are retryable. 4xx is not.
                    if 400 <= exc.code < 500:
                        raise last from exc
                except (OSError, subprocess.SubprocessError) as exc:
                    last = LLMError(f"curl transport failed: {exc}")
            if body is not None:
                return body
            if attempt < self.max_retries:
                time.sleep(_BACKOFF_BASE_SEC * (2**attempt))
        raise last or LLMError(f"{self.host} request failed")

    def _curl(self, method: str, url: str, payload: dict | None, headers: dict) -> dict:
        """One request over the curl binary. Raises _CurlHTTPError on 4xx/5xx and
        transport failures (code 0). Headers go through a 0600 temp file and the
        body through stdin so secrets and prompts never appear in argv."""
        fd, hdr_path = tempfile.mkstemp(prefix="summarize-hdr-", suffix=".txt")
        try:
            with os.fdopen(fd, "w") as f:
                f.write("".join(f"{h}: {v}\n" for h, v in headers.items()))
            args = [
                "curl", "-s", "-X", method, "-m", str(int(self.timeout)),
                "-H", f"@{hdr_path}",
            ]
            stdin_text = None
            if payload is not None:
                args += ["--data-binary", "@-"]
                stdin_text = json.dumps(payload)
            r = subprocess.run(
                [*args, "-w", "\n%{http_code}", url],
                input=stdin_text, capture_output=True, text=True,
                timeout=self.timeout + 5,
            )
        finally:
            with contextlib.suppress(OSError):
                os.unlink(hdr_path)
        raw = r.stdout
        body_text, sep, code_text = raw.rpartition("\n")
        if not sep or not code_text.strip().isdigit():
            # No HTTP status at all: connection refused, timeout, DNS failure.
            err = _CurlHTTPError(f"curl transport got no HTTP status: {r.stderr[:120]}")
            raise err
        code = int(code_text.strip())
        if code >= 400:
            err = _CurlHTTPError(f"{self.host} returned {code}: {body_text[:200]}")
            err.code = code
            raise err
        try:
            body = json.loads(body_text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"{self.host} returned non-JSON ({code}): {body_text[:120]!r}") from exc
        if not isinstance(body, dict):
            raise LLMError(f"{self.host} returned a non-object body ({code})")
        return body