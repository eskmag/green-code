"""Sikkerhetstester for workeren: hemmeligheter, git, prosesser og HTTP."""

import http.server
import os
import threading
import time
from pathlib import Path

import pytest

from greencode_worker import cli
from greencode_worker.client import ApiClient, ApiError
from greencode_worker.runner import CommandFailed, _run_once, safe_env


# ---------- Målt kode skal ikke se hemmelighetene til workeren ----------

def test_measured_code_does_not_inherit_worker_token(monkeypatch):
    monkeypatch.setenv("GREENCODE_WORKER_TOKEN", "hemmelig")
    monkeypatch.setenv("DATABASE_URL", "postgresql://x")
    _run_once('test -z "$GREENCODE_WORKER_TOKEN" && test -z "$DATABASE_URL"', None, 10)


def test_safe_env_keeps_what_programs_need(monkeypatch):
    monkeypatch.setenv("GREENCODE_WORKER_TOKEN", "hemmelig")
    env = safe_env()
    assert "PATH" in env and "HOME" in env
    assert not any(k.startswith("GREENCODE_") for k in env)


# ---------- Prosesser ----------

def test_timeout_kills_the_whole_process_group(tmp_path):
    marker = tmp_path / "marker"
    with pytest.raises(CommandFailed, match="tidsgrensen"):
        _run_once(f"(sleep 1; touch {marker}) & sleep 5", None, 0.3)
    time.sleep(1.5)
    assert not marker.exists(), "barnebarnprosessen overlevde tidsavbruddet"


def test_huge_stderr_is_capped_in_error(tmp_path):
    with pytest.raises(CommandFailed) as e:
        _run_once("head -c 5000000 /dev/zero | tr '\\\\0' x >&2; exit 3", None, 30)
    assert len(str(e.value)) < 2500


# ---------- git ----------

def test_clone_passes_url_after_double_dash_and_restricts_protocols(monkeypatch, tmp_path):
    calls = []

    def fake_git(*args, cwd=None):
        calls.append(args)
        return "abc123"
    monkeypatch.setattr(cli, "_git", fake_git)
    monkeypatch.setattr(cli, "measure_command", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stopp")))

    class C:
        submits = []
        def submit(self, aid, payload): self.submits.append(payload)
        def heartbeat(self, *a): pass

    cli.process_job({"id": 1, "repo_url": "https://example.org/r", "ref": "main", "setup": None,
                     "command": "true", "iterations": 1}, C(), None, "w1")
    clone = calls[0]
    assert "clone" in clone
    assert clone[clone.index("--") + 1] == "https://example.org/r"
    assert "protocol.allow=never" in clone and "protocol.https.allow=always" in clone


@pytest.mark.parametrize("ref", ["--upload-pack=x", "a..b", "a b"])
def test_worker_refuses_unsafe_ref_even_if_api_sent_it(ref):
    class C:
        submits = []
        def submit(self, aid, payload): self.submits.append(payload)
        def heartbeat(self, *a): pass
    c = C()
    cli.process_job({"id": 1, "repo_url": "https://example.org/r", "ref": ref, "setup": None,
                     "command": "true", "iterations": 1}, c, None, "w1")
    assert c.submits[-1]["status"] == "failed"
    assert "ref" in c.submits[-1]["error"]


@pytest.mark.parametrize("url", ["http://example.org/r", "file:///etc", "ext::sh -c id", "-u"])
def test_worker_refuses_non_https_repo(url):
    class C:
        submits = []
        def submit(self, aid, payload): self.submits.append(payload)
        def heartbeat(self, *a): pass
    c = C()
    cli.process_job({"id": 1, "repo_url": url, "ref": "main", "setup": None,
                     "command": "true", "iterations": 1}, c, None, "w1")
    assert c.submits[-1]["status"] == "failed"


# ---------- HTTP-klienten ----------

def test_client_requires_https_except_localhost():
    with pytest.raises(ValueError):
        ApiClient("http://green-code.example.org", "t")
    ApiClient("http://localhost:8077", "t")
    ApiClient("http://127.0.0.1:8077", "t")
    ApiClient("https://green-code-chi.vercel.app", "t")


def _serve(handler_cls):
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_client_does_not_follow_redirects_with_token():
    seen = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200); self.end_headers()
        do_POST = do_GET
        def log_message(self, *a): pass
    target = _serve(Target)

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stjel")
            self.end_headers()
        def log_message(self, *a): pass
    redirect = _serve(Redirect)

    client = ApiClient(f"http://127.0.0.1:{redirect.server_port}", "hemmelig-token")
    with pytest.raises(ApiError, match="videresend"):
        client.claim("w1")
    assert seen == []
    redirect.shutdown(); target.shutdown()

