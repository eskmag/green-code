"""Sikkerhetstester for workeren: validering av jobber og kloning med git."""

import pytest

from greencode_worker import cli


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
