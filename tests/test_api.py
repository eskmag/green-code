from conftest import ADMIN, WORKER

NEW = {"repo_url": "https://github.com/eskmag/green-code", "command": "echo hei", "iterations": 3}


def queue(client):
    r = client.post("/api/v1/analyses", json=NEW, headers=ADMIN)
    assert r.status_code == 201
    return r.json()["id"]


def result(client, aid, worker_id="w1", **body):
    body.setdefault("status", "done")
    if body["status"] == "done":
        body.setdefault("runs", [{"joules": 3.0, "seconds": 1.0}])
    return client.post(f"/api/v1/worker/analyses/{aid}/result", headers=WORKER,
                       json={"worker_id": worker_id, **body})


def claim(client, worker_id="w1"):
    return client.post("/api/v1/worker/claim", json={"worker_id": worker_id}, headers=WORKER)


# ---------- Grunnflyt (kø → worker → resultat) ----------

def test_full_flow_gives_net_energy_and_co2(client):
    aid = queue(client)
    job = claim(client).json()
    assert job["id"] == aid

    r = result(client, aid, backend="rapl", idle_watts=2.0,
               runs=[{"joules": 12.0, "seconds": 2.0}, {"joules": 14.0, "seconds": 2.0}])
    assert r.status_code == 200
    s = r.json()["summary"]
    assert s["joules_net_median"] == 9.0  # median av 8 og 10
    assert s["co2_mg"] > 0

    assert client.get(f"/api/v1/analyses/{aid}", headers=ADMIN).json()["status"] == "done"


def test_claim_returns_204_when_queue_is_empty(client):
    assert claim(client).status_code == 204


# ---------- Hengende jobber ----------

def test_job_running_over_an_hour_is_requeued_and_claimed_again(client, sql):
    aid = queue(client)
    assert claim(client, "w1").json()["id"] == aid
    sql("UPDATE analyses SET started_at = now() - interval '2 hours' WHERE id = %s", (aid,))

    job = claim(client, "w2")

    assert job.status_code == 200
    assert job.json()["id"] == aid
    row = client.get(f"/api/v1/analyses/{aid}", headers=ADMIN).json()
    assert row["status"] == "running"
    assert row["worker_id"] == "w2"


def test_job_running_under_an_hour_is_left_alone(client, sql):
    aid = queue(client)
    claim(client, "w1")
    sql("UPDATE analyses SET started_at = now() - interval '50 minutes' WHERE id = %s", (aid,))

    assert claim(client, "w2").status_code == 204
    assert client.get(f"/api/v1/analyses/{aid}", headers=ADMIN).json()["worker_id"] == "w1"


def test_finished_results_are_never_requeued(client, sql):
    aid = queue(client)
    claim(client)
    result(client, aid, status="failed", error="feilet med vilje")
    sql("UPDATE analyses SET started_at = now() - interval '5 hours' WHERE id = %s", (aid,))

    assert claim(client, "w2").status_code == 204
    assert client.get(f"/api/v1/analyses/{aid}", headers=ADMIN).json()["status"] == "failed"


# ---------- Er workeren i live? ----------

def test_claim_registers_worker_as_seen(client):
    claim(client, "laptop-1")  # tom kø er nok: hvert spørsmål teller som livstegn

    r = client.get("/api/v1/workers", headers=ADMIN)

    assert r.status_code == 200
    workers = r.json()
    assert [w["worker_id"] for w in workers] == ["laptop-1"]
    assert 0 <= workers[0]["seconds_since_seen"] < 10


def test_worker_seen_time_updates_on_every_claim(client, sql):
    claim(client, "laptop-1")
    sql("UPDATE workers SET last_seen_at = now() - interval '10 minutes'")
    assert client.get("/api/v1/workers", headers=ADMIN).json()[0]["seconds_since_seen"] > 500

    claim(client, "laptop-1")

    assert client.get("/api/v1/workers", headers=ADMIN).json()[0]["seconds_since_seen"] < 10


def test_workers_endpoint_needs_admin_token(client):
    assert client.get("/api/v1/workers").status_code == 401
    assert client.get("/api/v1/workers", headers=WORKER).status_code == 401


# ---------- Livstegn under måling ----------

def heartbeat(client, worker_id="w1", analysis_id=None):
    return client.post("/api/v1/worker/heartbeat", headers=WORKER,
                       json={"worker_id": worker_id, "analysis_id": analysis_id})


def test_heartbeat_updates_worker_seen_time(client, sql):
    claim(client, "laptop-1")
    sql("UPDATE workers SET last_seen_at = now() - interval '10 minutes'")

    assert heartbeat(client, "laptop-1").status_code == 204

    assert client.get("/api/v1/workers", headers=ADMIN).json()[0]["seconds_since_seen"] < 10


def test_heartbeat_needs_worker_token(client):
    r = client.post("/api/v1/worker/heartbeat", headers=ADMIN, json={"worker_id": "w1"})
    assert r.status_code == 401


def test_long_job_with_recent_heartbeat_is_not_requeued(client, sql):
    aid = queue(client)
    claim(client, "w1")
    sql("UPDATE analyses SET started_at = now() - interval '3 hours' WHERE id = %s", (aid,))

    heartbeat(client, "w1", aid)

    assert claim(client, "w2").status_code == 204
    row = client.get(f"/api/v1/analyses/{aid}", headers=ADMIN).json()
    assert row["status"] == "running"
    assert row["worker_id"] == "w1"


def test_job_with_old_heartbeat_is_requeued(client, sql):
    aid = queue(client)
    claim(client, "w1")
    heartbeat(client, "w1", aid)
    sql("UPDATE analyses SET started_at = now() - interval '3 hours', "
        "heartbeat_at = now() - interval '2 hours' WHERE id = %s", (aid,))

    assert claim(client, "w2").json()["id"] == aid


def test_heartbeat_from_other_worker_does_not_keep_job_alive(client, sql):
    aid = queue(client)
    claim(client, "w1")
    sql("UPDATE analyses SET started_at = now() - interval '2 hours' WHERE id = %s", (aid,))

    heartbeat(client, "w-annen", aid)

    assert claim(client, "w2").json()["id"] == aid


def test_requeue_is_logged_in_error_field(client, sql):
    aid = queue(client)
    claim(client, "w1")
    sql("UPDATE analyses SET started_at = now() - interval '2 hours' WHERE id = %s", (aid,))

    claim(client, "w2")

    error = client.get(f"/api/v1/analyses/{aid}", headers=ADMIN).json()["error"]
    assert "tilbake i kø" in error
    assert "w1" in error


# ---------- Sikkerhet ----------

import pytest  # noqa: E402


@pytest.mark.parametrize("ref", ["--upload-pack=touch /tmp/x", "-b", "main..dev", "a b",
                                 "main\nx", "", "refs/../x", "main;rm -rf /"])
def test_unsafe_refs_are_rejected(client, ref):
    r = client.post("/api/v1/analyses", json={**NEW, "ref": ref}, headers=ADMIN)
    assert r.status_code == 422


@pytest.mark.parametrize("ref", ["main", "v1.2.3", "feature/energi", "release-2026_12"])
def test_normal_refs_are_accepted(client, ref):
    assert client.post("/api/v1/analyses", json={**NEW, "ref": ref}, headers=ADMIN).status_code == 201


@pytest.mark.parametrize("url", ["http://github.com/a/b", "https://user:hemmelig@github.com/a/b",
                                 "https:///a/b", "https://github.com/a/b\n", "file:///etc/passwd",
                                 "https://github.com/a b"])
def test_unsafe_repo_urls_are_rejected(client, url):
    assert client.post("/api/v1/analyses", json={**NEW, "repo_url": url}, headers=ADMIN).status_code == 422


def test_result_from_other_worker_is_rejected(client):
    aid = queue(client)
    claim(client, "w1")

    assert result(client, aid, worker_id="w-annen").status_code == 409
    assert client.get(f"/api/v1/analyses/{aid}", headers=ADMIN).json()["status"] == "running"


def test_infinite_energy_is_rejected(client):
    aid = queue(client)
    claim(client, "w1")
    r = client.post(f"/api/v1/worker/analyses/{aid}/result", headers={**WORKER, "Content-Type": "application/json"},
                    content=b'{"worker_id":"w1","status":"done","runs":[{"joules":Infinity,"seconds":1}]}')
    assert r.status_code == 422


def test_too_many_runs_are_rejected(client):
    aid = queue(client)
    claim(client, "w1")
    assert result(client, aid, runs=[{"joules": 1.0, "seconds": 1.0}] * 101).status_code == 422


def test_oversized_meta_is_rejected(client):
    aid = queue(client)
    claim(client, "w1")
    assert result(client, aid, meta={"x": "a" * 20_000}).status_code == 422


def test_non_ascii_token_gives_401_not_500(client):
    r = client.get("/api/v1/analyses", headers={"Authorization": "Bearer æøå".encode()})
    assert r.status_code == 401


def test_huge_analysis_id_gives_client_error_not_500(client):
    assert client.get(f"/api/v1/analyses/{2**70}", headers=ADMIN).status_code in (404, 422)


def test_api_responses_are_not_cached_and_not_sniffed(client):
    r = client.get("/api/v1/analyses", headers=ADMIN)
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_api_docs_are_off_by_default(client):
    assert client.get("/api/docs").status_code == 404
    assert client.get("/api/openapi.json").status_code == 404
