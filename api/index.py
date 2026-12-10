"""green-code API.

Kjører som én Python-funksjon på Vercel. All trafikk til /api/* rutes hit
(se vercel.json). Workere på egne maskiner henter jobber herfra og laster
opp målingene; de trenger ingen åpne porter.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import statistics
from contextlib import contextmanager
from typing import Annotated, Any, Iterator, Literal, Optional
from urllib.parse import urlsplit

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, field_validator

DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "")
# Utslippsfaktor for strømmen workeren bruker. NO5 (Bergen) er standard.
# Erstattes av Electricity Maps senere.
CARBON_G_PER_KWH = float(os.environ.get("CARBON_G_PER_KWH", "21"))
CARBON_ZONE = os.environ.get("CARBON_ZONE", "NO5")

SCHEMA = """
CREATE TABLE IF NOT EXISTS analyses (
    id           BIGSERIAL PRIMARY KEY,
    repo_url     TEXT NOT NULL,
    ref          TEXT NOT NULL DEFAULT 'main',
    setup        TEXT,
    command      TEXT NOT NULL,
    iterations   INTEGER NOT NULL DEFAULT 10,
    status       TEXT NOT NULL DEFAULT 'queued'
                 CHECK (status IN ('queued', 'running', 'done', 'failed')),
    worker_id    TEXT,
    commit_sha   TEXT,
    backend      TEXT,
    precision    TEXT,
    idle_watts   DOUBLE PRECISION,
    runs         JSONB,
    summary      JSONB,
    meta         JSONB,
    error        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS analyses_queue_idx
    ON analyses (created_at) WHERE status = 'queued';
CREATE TABLE IF NOT EXISTS workers (
    worker_id    TEXT PRIMARY KEY,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE analyses ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ;
"""

# API-dokumentasjonen er av i produksjon. Sett ENABLE_API_DOCS=1 lokalt for å se den.
_DOCS = os.environ.get("ENABLE_API_DOCS") == "1"
app = FastAPI(title="green-code", version="0.1.0",
              docs_url="/api/docs" if _DOCS else None, redoc_url=None,
              openapi_url="/api/openapi.json" if _DOCS else None)


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    """Sier hvilket felt som er feil, uten å sende innsendte verdier tilbake."""
    errors = [{"felt": ".".join(str(p) for p in e["loc"] if p != "body"), "feil": e["msg"].removeprefix("Value error, ")}
              for e in exc.errors()]
    first = errors[0] if errors else {"felt": "", "feil": "ugyldig forespørsel"}
    return JSONResponse(status_code=422, content={
        "detail": f"Ugyldig verdi i «{first['felt']}»: {first['feil']}. Rett feltet og prøv igjen.",
        "errors": errors,
    })


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    # Svarene inneholder data bak token: aldri mellomlagre dem i nettleser eller CDN.
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response

_schema_ready = False


@contextmanager
def db() -> Iterator[psycopg.Connection]:
    global _schema_ready
    if not DATABASE_URL:
        raise HTTPException(503, "Databasen er ikke koblet til (DATABASE_URL mangler).")
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
        if not _schema_ready:
            conn.execute(SCHEMA)
            conn.commit()
            _schema_ready = True
        yield conn


def _token_check(expected: str, authorization: Optional[str]) -> None:
    if not expected:
        raise HTTPException(503, "Tokenet er ikke satt i miljøvariablene på serveren.")
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    # Sammenlign som bytes: compare_digest feiler på str med tegn utenfor ASCII.
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(401, "Ugyldig eller manglende token.")


def require_admin(authorization: Optional[str] = Header(None)) -> None:
    _token_check(ADMIN_TOKEN, authorization)


def require_worker(authorization: Optional[str] = Header(None)) -> None:
    _token_check(WORKER_TOKEN, authorization)


# ---------- Modeller ----------

# Git-refer som gren- og tagnavn. Ingen ledende bindestrek (ville blitt lest som
# et flagg til git), ingen mellomrom, kontrolltegn eller "..".
_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]*$")
DbId = Annotated[int, Path(ge=1, le=2**63 - 1)]


class AnalysisIn(BaseModel):
    repo_url: str = Field(..., max_length=500)
    ref: str = Field("main", min_length=1, max_length=200)
    setup: Optional[str] = Field(None, max_length=1000,
                                 description="Kjøres én gang før målingen, telles ikke")
    command: str = Field(..., min_length=1, max_length=1000)
    iterations: int = Field(10, ge=1, le=50)

    @field_validator("repo_url")
    @classmethod
    def https_only(cls, v: str) -> str:
        if not v.startswith("https://") or any(c.isspace() or ord(c) < 32 for c in v):
            raise ValueError("repo_url må være en https://-adresse uten mellomrom")
        parts = urlsplit(v)
        if not parts.hostname:
            raise ValueError("repo_url mangler vertsnavn, for eksempel https://github.com/bruker/repo")
        if parts.username or parts.password:
            raise ValueError("repo_url kan ikke inneholde brukernavn eller passord. "
                             "Bare offentlige repoer støttes.")
        return v

    @field_validator("ref")
    @classmethod
    def safe_ref(cls, v: str) -> str:
        if not _REF_RE.match(v) or ".." in v or v.endswith((".", "/", ".lock")):
            raise ValueError("ref må være et gren- eller tagnavn (bokstaver, tall, . _ / -) "
                             "og kan ikke starte med bindestrek")
        return v


class RunIn(BaseModel):
    joules: float = Field(..., ge=0, allow_inf_nan=False)
    seconds: float = Field(..., gt=0, allow_inf_nan=False)


META_MAX_BYTES = 10_000


class ResultIn(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=100)
    status: Literal["done", "failed"]
    commit_sha: Optional[str] = Field(None, max_length=64)
    backend: Optional[str] = Field(None, max_length=50)
    precision: Optional[str] = Field(None, max_length=50)
    idle_watts: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    runs: list[RunIn] = Field(default_factory=list, max_length=100)
    meta: dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = Field(None, max_length=5000)

    @field_validator("meta")
    @classmethod
    def small_meta(cls, v: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(v)) > META_MAX_BYTES:
            raise ValueError(f"meta kan være på høyst {META_MAX_BYTES} byte")
        return v


class ClaimIn(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=100)


class HeartbeatIn(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=100)
    analysis_id: Optional[int] = Field(None, ge=1, le=2**63 - 1)


# ---------- Beregninger ----------

def summarize(runs: list[RunIn], idle_watts: float) -> dict[str, Any]:
    """Netto energi per kjøring, spredning og CO₂."""
    net = [max(r.joules - idle_watts * r.seconds, 0.0) for r in runs]
    secs = [r.seconds for r in runs]
    median_j = statistics.median(net)
    mean_j = statistics.fmean(net)
    spread = (statistics.stdev(net) / mean_j * 100) if len(net) > 1 and mean_j > 0 else None
    kwh = median_j / 3.6e6
    return {
        "joules_net_median": round(median_j, 3),
        "seconds_median": round(statistics.median(secs), 4),
        "watts_net_avg": round(median_j / statistics.median(secs), 2),
        "spread_pct": round(spread, 2) if spread is not None else None,
        "kwh": kwh,
        "co2_mg": round(kwh * CARBON_G_PER_KWH * 1000, 4),
        "carbon_g_per_kwh": CARBON_G_PER_KWH,
        "carbon_zone": CARBON_ZONE,
        "iterations": len(runs),
    }


# ---------- Endepunkter ----------

@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "database": bool(DATABASE_URL),
            "admin_token": bool(ADMIN_TOKEN), "worker_token": bool(WORKER_TOKEN)}


LIST_COLUMNS = ("id, repo_url, ref, command, iterations, status, worker_id, commit_sha, "
                "backend, summary, error, created_at, started_at, finished_at")


@app.post("/api/v1/analyses", status_code=201, dependencies=[Depends(require_admin)])
def create_analysis(body: AnalysisIn) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute(
            "INSERT INTO analyses (repo_url, ref, setup, command, iterations) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING " + LIST_COLUMNS,
            (body.repo_url, body.ref, body.setup, body.command, body.iterations),
        ).fetchone()
        conn.commit()
    return row


@app.get("/api/v1/analyses", dependencies=[Depends(require_admin)])
def list_analyses(limit: int = 50) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 200))
    with db() as conn:
        return conn.execute(
            f"SELECT {LIST_COLUMNS} FROM analyses ORDER BY created_at DESC LIMIT %s",
            (limit,),
        ).fetchall()


@app.get("/api/v1/analyses/{analysis_id}", dependencies=[Depends(require_admin)])
def get_analysis(analysis_id: DbId) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute("SELECT * FROM analyses WHERE id = %s", (analysis_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Fant ingen analyse med den id-en.")
    return row


@app.get("/api/v1/workers", dependencies=[Depends(require_admin)])
def list_workers() -> list[dict[str, Any]]:
    with db() as conn:
        return conn.execute(
            "SELECT worker_id, last_seen_at, "
            "round(extract(epoch FROM now() - last_seen_at)::numeric, 1)::float "
            "AS seconds_since_seen FROM workers ORDER BY last_seen_at DESC"
        ).fetchall()


@app.post("/api/v1/worker/claim", dependencies=[Depends(require_worker)],
          response_model=None)
def claim_job(body: ClaimIn) -> Response | dict[str, Any]:
    """Gir workeren den eldste ventende jobben. SKIP LOCKED gjør at flere
    workere kan spørre samtidig uten å få samme jobb.

    Hvert kall er også et livstegn fra workeren. Jobber uten livstegn i over
    en time antas å høre til en død worker og settes tilbake i kø."""
    with db() as conn:
        _mark_seen(conn, body.worker_id)
        conn.execute(
            """
            UPDATE analyses
               SET status = 'queued', worker_id = NULL, started_at = NULL,
                   heartbeat_at = NULL,
                   error = 'Satt tilbake i kø ' || to_char(now() AT TIME ZONE 'Europe/Oslo',
                           'YYYY-MM-DD HH24:MI') || ': ingen livstegn fra ' || worker_id
                           || ' på over en time. Måles på nytt.'
             WHERE status = 'running'
               AND COALESCE(heartbeat_at, started_at) < now() - interval '1 hour'
            """
        )
        row = conn.execute(
            """
            UPDATE analyses
               SET status = 'running', worker_id = %s, started_at = now()
             WHERE id = (SELECT id FROM analyses
                          WHERE status = 'queued'
                          ORDER BY created_at
                          FOR UPDATE SKIP LOCKED
                          LIMIT 1)
         RETURNING id, repo_url, ref, setup, command, iterations
            """,
            (body.worker_id,),
        ).fetchone()
        conn.commit()
    if not row:
        return Response(status_code=204)
    return row


def _mark_seen(conn: psycopg.Connection, worker_id: str) -> None:
    conn.execute(
        "INSERT INTO workers (worker_id, last_seen_at) VALUES (%s, now()) "
        "ON CONFLICT (worker_id) DO UPDATE SET last_seen_at = now()",
        (worker_id,),
    )


@app.post("/api/v1/worker/heartbeat", status_code=204, dependencies=[Depends(require_worker)])
def worker_heartbeat(body: HeartbeatIn) -> Response:
    """Livstegn mens workeren måler. Holder jobben i live så den ikke settes
    tilbake i kø, men bare hvis det er workeren som har den."""
    with db() as conn:
        _mark_seen(conn, body.worker_id)
        if body.analysis_id is not None:
            conn.execute(
                "UPDATE analyses SET heartbeat_at = now() "
                "WHERE id = %s AND worker_id = %s AND status = 'running'",
                (body.analysis_id, body.worker_id),
            )
        conn.commit()
    return Response(status_code=204)


@app.post("/api/v1/worker/analyses/{analysis_id}/result",
          dependencies=[Depends(require_worker)])
def submit_result(analysis_id: DbId, body: ResultIn) -> dict[str, Any]:
    summary = None
    if body.status == "done":
        if not body.runs:
            raise HTTPException(422, "En fullført analyse må ha minst én kjøring.")
        summary = summarize(body.runs, body.idle_watts or 0.0)
    with db() as conn:
        row = conn.execute(
            """
            UPDATE analyses
               SET status = %s, commit_sha = %s, backend = %s, precision = %s,
                   idle_watts = %s, runs = %s, summary = %s, meta = %s, error = %s,
                   finished_at = now()
             WHERE id = %s AND status = 'running' AND worker_id = %s
         RETURNING id, status, summary
            """,
            (body.status, body.commit_sha, body.backend, body.precision, body.idle_watts,
             Jsonb([r.model_dump() for r in body.runs]),
             Jsonb(summary) if summary else None, Jsonb(body.meta), body.error,
             analysis_id, body.worker_id),
        ).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(409, "Analysen finnes ikke, kjører ikke eller er tatt over av en annen "
                                 "worker. Resultatet er ikke lagret.")
    return row
