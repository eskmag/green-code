"""Tester for at workeren tåler nettfeil og sender livstegn uten å forstyrre målingen."""

from greencode_worker import cli
from greencode_worker.client import ApiError
from greencode_worker.energy import Measurement
from greencode_worker.runner import measure_command


class FakeBackend:
    """Logger når målevinduet er åpent, så vi kan sjekke at livstegn havner utenfor."""
    name = "fake"
    precision = "estimate"

    def __init__(self, events):
        self.events = events

    def available(self):
        return True

    def start(self):
        self.events.append("start")

    def stop(self):
        self.events.append("stop")
        return Measurement(joules=1.0, seconds=0.1)


def test_heartbeat_is_only_called_outside_the_measurement_window():
    events = []
    measure_command("true", FakeBackend(events), iterations=3, warmup=1, idle_seconds=0,
                    between=lambda: events.append("hb"), log=lambda *_: None)

    open_window = False
    for e in events:
        if e == "start":
            open_window = True
        elif e == "stop":
            open_window = False
        else:
            assert not open_window, f"livstegn inne i et målevindu: {events}"
    assert events.count("hb") >= 3


class FakeClient:
    def __init__(self, submit_failures=0, submit_error=None):
        self.submit_failures = submit_failures
        self.submit_error = submit_error or ApiError("nettet er nede")
        self.submits = []

    def submit(self, aid, payload):
        self.submits.append(payload)
        if len(self.submits) <= self.submit_failures:
            raise self.submit_error
        return {"id": aid}

    def heartbeat(self, worker_id, analysis_id=None):
        pass


def test_submit_is_retried_after_network_error(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    client = FakeClient(submit_failures=2)

    assert cli.submit_with_retry(client, 7, {"status": "done"}) is True
    assert len(client.submits) == 3


def test_submit_gives_up_without_crashing(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    client = FakeClient(submit_failures=100)

    assert cli.submit_with_retry(client, 7, {"status": "done"}, attempts=4) is False
    assert len(client.submits) == 4


def test_conflict_is_not_retried(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    client = FakeClient(submit_failures=100, submit_error=ApiError("409 fra ...", status=409))

    assert cli.submit_with_retry(client, 7, {"status": "done"}) is False
    assert len(client.submits) == 1


def test_unexpected_error_in_job_is_reported_as_failed(monkeypatch):
    def boom(*_a, **_k):
        raise ValueError("noe uventet")
    monkeypatch.setattr(cli, "_git", boom)
    client = FakeClient()
    job = {"id": 3, "repo_url": "https://example.org/r", "ref": "main", "setup": None,
           "command": "true", "iterations": 1}

    cli.process_job(job, client, None, worker_id="w1")

    assert client.submits[-1]["status"] == "failed"
    assert "noe uventet" in client.submits[-1]["error"]
    assert client.submits[-1]["worker_id"] == "w1"
