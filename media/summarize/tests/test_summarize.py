"""Offline tests for the summarize skill. All LLM traffic is a fake server."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from summarize.client import ChatClient, LLMError
from summarize.pipeline import (
    filter_month, iter_batches, load_records, run, run_map, run_reduce,
)


# ---------------------------------------------------------------------------
# fake OpenAI-compatible endpoint

class _FakeLLM(BaseHTTPRequestHandler):
    """Echoes the user prompt back; deterministic, thread-safe, counts calls."""

    server_version = "FakeLLM/1"

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        with self.server.lock:  # type: ignore[attr-defined]
            self.server.calls.append(body["messages"][-1]["content"])  # type: ignore[attr-defined]
        out = json.dumps({
            "choices": [{"message": {"content": "DIGEST PART"}, "finish_reason": "stop"}],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):  # silence
        pass


@pytest.fixture()
def llm_server():
    srv = HTTPServer(("127.0.0.1", 0), _FakeLLM)
    srv.calls = []  # type: ignore[attr-defined]
    srv.lock = threading.Lock()  # type: ignore[attr-defined]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()


def _client(srv, **kw):
    return ChatClient(host=f"http://127.0.0.1:{srv.server_port}", **kw)


def _records(n=7, with_dates=True):
    return [
        {"id": f"r{i}", "text": f"Story {i} about topic {i % 3} with detail " + "x" * 40,
         **({"date": f"2026-12-{(i % 28) + 1:02d}"} if with_dates else {})}
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# client

def _fake_response(body_bytes: bytes):
    import io

    r = io.BytesIO(body_bytes)
    r.headers = {"Content-Type": "application/json"}
    return r


def test_client_retries_5xx_then_raises():
    calls = []

    def fake_urlopen(req, timeout):
        calls.append(1)
        import urllib.error

        raise urllib.error.HTTPError(req.full_url, 503, "unavail", {}, _fake_response(b'{"error":"boom"}'))

    with patch("summarize.client.urllib.request.urlopen", fake_urlopen):
        c = ChatClient(host="http://x", max_retries=2)
        with pytest.raises(LLMError):
            c.chat("sys", "user")
    assert len(calls) == 3  # initial + 2 retries


def test_client_4xx_raises_immediately():
    import urllib.error

    calls = []

    def fake_urlopen(req, timeout):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, _fake_response(b'{"error":"bad"}'))

    with patch("summarize.client.urllib.request.urlopen", fake_urlopen):
        with pytest.raises(LLMError):
            ChatClient(host="http://x").chat("s", "u")
    assert len(calls) == 1


def test_client_length_truncation_raises():
    body = json.dumps({"choices": [{"message": {"content": "cut off"},
                                    "finish_reason": "length"}]}).encode()
    with patch("summarize.client.urllib.request.urlopen",
               lambda req, timeout: _fake_response(body)):
        with pytest.raises(LLMError):
            ChatClient(host="http://x").chat("s", "u")


def test_client_rejects_bad_host():
    with pytest.raises(ValueError):
        ChatClient(host="ftp://x")


def test_client_falls_back_to_curl_when_os_blocks_sockets(llm_server):
    """macOS Local Network denial (EHOSTUNREACH via URLError.reason) must switch
    transports for the rest of the session and still complete the request."""
    import urllib.error

    client = _client(llm_server)

    def blocked(req, timeout):
        raise urllib.error.URLError(OSError(65, "No route to host"))

    with patch("summarize.client.urllib.request.urlopen", blocked):
        assert client.chat("system", "hello") == "DIGEST PART"  # via curl now
    assert client._use_curl is True


def test_client_curl_transport_parses_status_and_body(tmp_path, llm_server):
    client = _client(llm_server)
    client._use_curl = True
    reply = client.chat("system", "hello")
    assert reply == "DIGEST PART"


# ---------------------------------------------------------------------------
# record loading / month filter

def test_load_records_jsonl_and_array(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_text('\n'.join(json.dumps(r) for r in _records(3)))
    assert len(load_records(p, id_key="id", text_key="text")) == 3
    p2 = tmp_path / "in.json"
    p2.write_text(json.dumps(_records(2)))
    assert len(load_records(p2, id_key="id", text_key="text")) == 2


def test_load_records_missing_text_raises(tmp_path):
    p = tmp_path / "bad.jsonl"
    p.write_text('{"id": "x"}\n')
    with pytest.raises(ValueError):
        load_records(p, id_key="id", text_key="text")


def test_filter_month():
    recs = _records(5)
    assert len(filter_month(recs, "2026-12", date_key="date")) == 5
    assert filter_month(recs, None, date_key="date") == recs
    with pytest.raises(ValueError):
        filter_month(recs, "2026-11", date_key="date")  # empty month fails loudly
    with pytest.raises(ValueError):
        filter_month(recs, "2026-1", date_key="date")


# ---------------------------------------------------------------------------
# batching

def test_iter_batches_respects_budget():
    items = [{"summary": "s" * 100} for _ in range(5)]
    batches = list(iter_batches(items, 250, text_key="summary"))
    assert [len(b) for b in batches] == [2, 2, 1]  # never over budget once started


# ---------------------------------------------------------------------------
# full run: map + reduce + resume

def test_run_end_to_end_and_resume(tmp_path, llm_server):
    inp = tmp_path / "month.jsonl"
    inp.write_text('\n'.join(json.dumps(r) for r in _records(7)))
    out = tmp_path / "out"
    c = _client(llm_server)

    rep1 = run(_records(7), c, out)
    assert rep1["summarized"] == 7 and rep1["cached"] == 0
    assert (out / "digest.md").exists()
    assert (out / "report.json").exists()
    n_calls = len(llm_server.calls)

    # resume: same inputs, everything cached — zero new LLM calls
    rep2 = run(_records(7), c, out)
    assert rep2["summarized"] == 0 and rep2["cached"] == 7
    assert len(llm_server.calls) == n_calls
    assert (out / "digest.md").read_text() != ""


def test_run_month_filter_skips_other_months(tmp_path, llm_server):
    recs = _records(6)
    c = _client(llm_server)
    rep = run(recs, c, tmp_path / "out", month="2026-12")
    assert rep["items"] == 6


def test_run_map_synthesizes_ids_for_missing_id(tmp_path, llm_server):
    recs = [{"text": f"no id here {i}"} for i in range(3)]
    c = _client(llm_server)
    rep = run_map(recs, c, tmp_path, id_key="id", text_key="text", sentences=2)
    assert rep["summarized"] == 3
    lines = [json.loads(l) for l in (tmp_path / "summaries.jsonl").read_text().splitlines()]
    assert all(r["id"].startswith("item-") for r in lines)


def test_run_reduce_multi_level(tmp_path, llm_server):
    # 100-char items, 250-char budget -> 2 per batch -> 3 parts -> folded to 1
    items = [{"id": str(i), "summary": "s" * 100} for i in range(5)]
    digest = run_reduce(items, _client(llm_server), tmp_path, batch_chars=250)
    assert digest == "DIGEST PART"
    assert (tmp_path / "reduce-0-2.txt").exists()   # 3 level-0 parts
    assert (tmp_path / "reduce-1-0.txt").exists()   # folded to one
    assert not (tmp_path / "reduce-1-1.txt").exists()


def test_run_reduce_stall_raises(tmp_path, llm_server):
    # Pre-existing level-0 parts too big to merge (each > half the budget) must
    # fail loudly instead of looping forever.
    for i in range(3):
        (tmp_path / f"reduce-0-{i}.txt").write_text("s" * 500, encoding="utf-8")
    with pytest.raises(ValueError, match="did not converge"):
        run_reduce([], _client(llm_server), tmp_path, batch_chars=400)


def test_run_reduce_reuses_existing_batch_files(tmp_path, llm_server):
    items = [{"id": str(i), "summary": "s" * 100} for i in range(5)]
    c = _client(llm_server)
    run_reduce(items, c, tmp_path, batch_chars=250)
    n = len(llm_server.calls)
    run_reduce(items, c, tmp_path, batch_chars=250)
    assert len(llm_server.calls) == n