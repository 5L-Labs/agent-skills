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
    _reduce_fingerprint, filter_month, iter_batches, load_records, run, run_map,
    run_reduce,
)


# ---------------------------------------------------------------------------
# fake OpenAI-compatible endpoint

class _FakeLLM(BaseHTTPRequestHandler):
    """Echoes the user prompt back; deterministic, thread-safe, counts calls."""

    server_version = "FakeLLM/1"

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        content = body["messages"][-1]["content"]
        with self.server.lock:  # type: ignore[attr-defined]
            self.server.calls.append(content)  # type: ignore[attr-defined]
        # Test hooks: a prompt of "STATUS:<code>" answers with that HTTP code
        # (unless the code is 200, which answers with a non-JSON body).
        if content.startswith("STATUS:"):
            code = int(content.split(":", 1)[1])
            out = b"this is not json" if code == 200 else b'{"error":"boom"}'
            self.send_response(code)
            self.send_header("Content-Type", "text/html" if code == 200 else "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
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


def test_client_curl_4xx_raises_immediately(llm_server):
    client = _client(llm_server, max_retries=2)
    client._use_curl = True
    with pytest.raises(LLMError, match="400"):
        client.chat("s", "STATUS:400")
    assert sum("STATUS:400" in c for c in llm_server.calls) == 1


def test_client_curl_5xx_retries(llm_server):
    client = _client(llm_server, max_retries=2)
    client._use_curl = True
    with pytest.raises(LLMError):
        client.chat("s", "STATUS:503")
    assert sum("STATUS:503" in c for c in llm_server.calls) == 3


def test_client_curl_non_json_2xx_raises_llm_error(llm_server):
    client = _client(llm_server)
    client._use_curl = True
    with pytest.raises(LLMError, match="non-JSON"):
        client.chat("s", "STATUS:200")


def test_client_urllib_non_json_2xx_raises_llm_error():
    with patch("summarize.client.urllib.request.urlopen",
               lambda req, timeout: _fake_response(b"<html>gateway error</html>")):
        with pytest.raises(LLMError, match="non-JSON"):
            ChatClient(host="http://x").chat("s", "u")


def test_client_urllib_malformed_choices_raises_llm_error():
    body = json.dumps({"choices": "oops"}).encode()
    with patch("summarize.client.urllib.request.urlopen",
               lambda req, timeout: _fake_response(body)):
        with pytest.raises(LLMError, match="no usable choice"):
            ChatClient(host="http://x").chat("s", "u")


def test_get_models_http_error_raises_without_curl_fallback():
    import urllib.error

    def fake_urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, _fake_response(b"oops"))

    with patch("summarize.client.urllib.request.urlopen", fake_urlopen):
        with pytest.raises(LLMError, match="500"):
            ChatClient(host="http://x", max_retries=0).get_models()


def test_curl_headers_not_in_argv(llm_server):
    """The Authorization header must never appear in the curl process args."""
    import subprocess as sp

    client = _client(llm_server, api_key="sekrit-token")
    client._use_curl = True
    real_run = sp.run
    seen = []

    def spy_run(*a, **kw):
        seen.append(a[0] if a else kw.get("args"))
        return real_run(*a, **kw)

    with patch("summarize.client.subprocess.run", spy_run):
        client.chat("s", "hello")
    argv = seen[0]
    assert "sekrit-token" not in " ".join(argv)
    assert client.chat("s", "hello again") == "DIGEST PART"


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
    with pytest.raises(ValueError):  # month 13 is not a calendar month
        filter_month(recs, "2026-13", date_key="date")
    with pytest.raises(ValueError):  # empty string is not "no filter"
        filter_month(recs, "", date_key="date")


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


def test_run_map_preserves_falsey_ids(tmp_path, llm_server):
    """id 0 and "" are real ids — they must not be replaced by synthetic ones."""
    recs = [{"id": 0, "text": "zero id story"}, {"id": "", "text": "empty id story"}]
    run_map(recs, _client(llm_server), tmp_path, id_key="id", text_key="text", sentences=2)
    lines = [json.loads(l) for l in (tmp_path / "summaries.jsonl").read_text().splitlines()]
    assert {r["id"] for r in lines} == {"0", ""}


def test_run_map_dedupes_duplicate_records(tmp_path, llm_server):
    """Two records with the same (id, text) cost one LLM call, not two."""
    dup = {"id": "d", "text": "the same story twice"}
    recs = [dup, {"id": "solo", "text": "a different story"}, dict(dup)]
    n_before = len(llm_server.calls)
    rep = run_map(recs, _client(llm_server), tmp_path, id_key="id", text_key="text", sentences=2)
    assert len(llm_server.calls) - n_before == 2
    assert rep["summarized"] == 2 and rep["cached"] == 1


def test_run_map_failure_drains_and_caches_successes(tmp_path, llm_server):
    """A failing request must not discard other completed results."""
    recs = [
        {"id": "a", "text": "story a"},
        {"id": "b", "text": "story b"},
        {"id": "bad", "text": "STATUS:503 story that fails"},
        {"id": "c", "text": "story c"},
    ]
    c = _client(llm_server, max_retries=0)
    with pytest.raises(LLMError):
        run_map(recs, c, tmp_path, id_key="id", text_key="text", sentences=2)
    # rerun without the poison record: everything else is already cached
    n_before = len(llm_server.calls)
    rep = run_map(recs[:2] + recs[3:], c, tmp_path, id_key="id", text_key="text", sentences=2)
    assert len(llm_server.calls) == n_before
    assert rep["summarized"] == 0 and rep["cached"] == 3


def test_run_reduce_multi_level(tmp_path, llm_server):
    # 100-char items, 250-char budget -> 2 per batch -> 3 parts -> folded to 1
    items = [{"id": str(i), "summary": "s" * 100} for i in range(5)]
    fp = _reduce_fingerprint(items, 250)
    digest = run_reduce(items, _client(llm_server), tmp_path, batch_chars=250)
    assert digest == "DIGEST PART"
    assert (tmp_path / f"reduce-{fp}-0-2.txt").exists()   # 3 level-0 parts
    assert (tmp_path / f"reduce-{fp}-1-0.txt").exists()   # folded to one
    assert not (tmp_path / f"reduce-{fp}-1-1.txt").exists()


def test_part_index_sorts_numerically():
    """Batch 10 must sort after batch 2 when ordering fold parts."""
    from summarize.pipeline import _part_index

    names = [Path(f"reduce-abc-1-{i}.txt") for i in [10, 2, 1, 0, 11, 3]]
    ordered = [p.stem.rsplit("-", 1)[1] for p in sorted(names, key=_part_index)]
    assert ordered == ["0", "1", "2", "3", "10", "11"]


def test_run_reduce_eleven_parts_no_tmp_leftovers(tmp_path, llm_server):
    """A many-part fold completes and leaves no partial-write .tmp files."""
    items = [{"id": str(i), "summary": "s" * 100} for i in range(22)]
    run_reduce(items, _client(llm_server), tmp_path, batch_chars=250)
    assert not list(tmp_path.glob("*.tmp"))


def test_run_reduce_stale_fingerprint_not_reused(tmp_path, llm_server):
    """Changing the summaries or batch budget must not read old fold files."""
    items = [{"id": str(i), "summary": "s" * 100} for i in range(5)]
    run_reduce(items, _client(llm_server), tmp_path, batch_chars=250)
    stale = _reduce_fingerprint(items, 250)
    # poison the old fingerprint's level-0 file with recognizable junk
    (tmp_path / f"reduce-{stale}-0-0.txt").write_text("STALE CONTENT", encoding="utf-8")
    changed = [{"id": str(i), "summary": "t" * 100} for i in range(5)]
    new_fp = _reduce_fingerprint(changed, 250)
    assert new_fp != stale
    digest = run_reduce(changed, _client(llm_server), tmp_path, batch_chars=250)
    assert "STALE CONTENT" not in digest
    assert (tmp_path / f"reduce-{new_fp}-0-0.txt").read_text(encoding="utf-8") != "STALE CONTENT"


def test_run_changed_model_recomputes_map_and_reduce(tmp_path):
    """A model change must redo the map, and if the summaries differ, the fold."""
    import http.server

    class _EchoModelLLM(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n))
            out = json.dumps({
                "choices": [{"message": {"content": f"PART-{body['model']}"},
                             "finish_reason": "stop"}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _EchoModelLLM)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        recs = _records(7)
        out = tmp_path / "out"
        run(recs, _client(srv, model="m-a"), out)
        # switch model: map must recompute (new prompt_sha), and since the fake
        # summaries now differ, the reduce fingerprint changes too.
        rep2 = run(recs, _client(srv, model="m-b"), out)
        assert rep2["summarized"] == 7 and rep2["cached"] == 0
        rows = [json.loads(l) for l in (out / "summaries.jsonl").read_text().splitlines()]
        assert {r["model"] for r in rows} == {"m-a", "m-b"}
        # the digest was refolded from the m-b summaries, not left over from m-a
        assert (out / "digest.md").read_text().startswith("PART-m-b")
    finally:
        srv.shutdown()


def test_run_reduce_stall_raises(tmp_path, llm_server):
    # Pre-existing level-0 parts too big to merge (each > half the budget) must
    # fail loudly instead of looping forever.
    fp = _reduce_fingerprint([], 400)
    for i in range(3):
        (tmp_path / f"reduce-{fp}-0-{i}.txt").write_text("s" * 500, encoding="utf-8")
    with pytest.raises(ValueError, match="did not converge"):
        run_reduce([], _client(llm_server), tmp_path, batch_chars=400)


def test_cli_rejects_nonpositive_batch_chars(tmp_path, capsys):
    from summarize.cli import main

    inp = tmp_path / "in.jsonl"
    inp.write_text(json.dumps(_records(2)))
    for bad in ("0", "-5"):
        code = main(["run", str(inp), "--out-dir", str(tmp_path / "out"),
                     "--batch-chars", bad])
        assert code == 1
        assert "batch-chars must be positive" in capsys.readouterr().err


def test_run_reduce_reuses_existing_batch_files(tmp_path, llm_server):
    items = [{"id": str(i), "summary": "s" * 100} for i in range(5)]
    c = _client(llm_server)
    run_reduce(items, c, tmp_path, batch_chars=250)
    n = len(llm_server.calls)
    run_reduce(items, c, tmp_path, batch_chars=250)
    assert len(llm_server.calls) == n