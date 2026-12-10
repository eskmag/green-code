"""Kommandolinje for workeren.

  greencode-worker info                    viser tilgjengelige målebackends
  greencode-worker measure "<kommando>"    måler en kommando lokalt (fase 1)
  greencode-worker run [--once]            henter og kjører jobber fra API-et
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__
from .client import ApiClient, ApiError
from .energy import EstimateBackend, RaplBackend, pick_backend
from .runner import CommandFailed, _run_once, measure_command, safe_env

# Samme regel som i API-et. Workeren sjekker selv også, i tilfelle API-et er kompromittert.
_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]*$")
SETUP_TIMEOUT_SECONDS = 1800


class JobRejected(RuntimeError):
    pass


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        sys.exit(f"Miljøvariabelen {name} mangler.")
    return value


def cmd_info(_: argparse.Namespace) -> int:
    rapl = RaplBackend()
    print(f"greencode-worker {__version__}")
    print(f"RAPL-domener funnet: {[d.name for d in rapl.domains] or 'ingen'}")
    if rapl.domains and not rapl.available():
        print("  RAPL finnes, men energy_uj kan ikke leses. Se README om tilgang.")
    print(f"RAPL tilgjengelig:   {rapl.available()}")
    print(f"Estimat tilgjengelig: {EstimateBackend().available()}")
    print(f"Valgt backend:        {pick_backend().name}")
    return 0


def cmd_measure(args: argparse.Namespace) -> int:
    backend = pick_backend(args.backend)
    try:
        result = measure_command(args.command, backend, cwd=Path(args.cwd) if args.cwd else None,
                                 iterations=args.iterations, warmup=args.warmup,
                                 idle_seconds=args.idle)
    except CommandFailed as e:
        print(e, file=sys.stderr)
        return 1
    print()
    print(result.describe())
    if args.json:
        print(json.dumps(result.as_payload(), indent=2))
    return 0


def _git(*args: str, cwd: Path | None = None) -> str:
    env = safe_env({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull})
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True, timeout=300, env=env, stdin=subprocess.DEVNULL).stdout.strip()


def _check_job(job: dict) -> None:
    url, ref = str(job.get("repo_url", "")), str(job.get("ref", ""))
    if not url.startswith("https://") or any(c.isspace() for c in url):
        raise JobRejected(f"Avviste jobben: repo_url må være en https://-adresse, fikk {url!r}.")
    if not _REF_RE.match(ref) or ".." in ref:
        raise JobRejected(f"Avviste jobben: ugyldig ref {ref!r}. Bruk et gren- eller tagnavn.")


def _clone(url: str, ref: str, dest: Path) -> None:
    # Bare https, ingen undermoduler, og "--" så url og mappe aldri leses som flagg.
    _git("-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
         "clone", "--depth", "1", "--no-recurse-submodules", "--branch", ref,
         "--", url, str(dest))


def _make_non_dumpable() -> None:
    """Gjør /proc/<pid>/environ og ptrace utilgjengelig for andre prosesser som
    samme bruker, også koden vi måler. Ellers kunne den lest tokenet fra foreldre-
    prosessen. Barneprosesser blir vanlige igjen ved exec. Bare Linux."""
    if not sys.platform.startswith("linux"):
        return
    try:
        PR_SET_DUMPABLE = 4
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    except (OSError, AttributeError) as e:
        print(f"Advarsel: klarte ikke å skjule prosessminnet ({e}).", file=sys.stderr)


HEARTBEAT_SECONDS = 60


class Heartbeat:
    """Sender livstegn høyst én gang per intervall. Feil logges, men stopper ikke målingen."""

    def __init__(self, client, worker_id: str, analysis_id: int,
                 interval: float = HEARTBEAT_SECONDS) -> None:
        self.client, self.worker_id, self.analysis_id = client, worker_id, analysis_id
        self.interval = interval
        self.last = time.monotonic()

    def __call__(self) -> None:
        if time.monotonic() - self.last < self.interval:
            return
        self.last = time.monotonic()
        try:
            self.client.heartbeat(self.worker_id, self.analysis_id)
        except ApiError as e:
            print(f"Livstegn feilet (fortsetter): {e}", file=sys.stderr)


def submit_with_retry(client, analysis_id: int, payload: dict, attempts: int = 6) -> bool:
    """Laster opp resultatet og prøver igjen ved nettfeil. 409 betyr at jobben
    er tatt tilbake av serveren, så da gir vi opp med en gang."""
    delay = 5.0
    for attempt in range(1, attempts + 1):
        try:
            client.submit(analysis_id, payload)
            return True
        except ApiError as e:
            if e.status == 409:
                print(f"Serveren godtok ikke resultatet for #{analysis_id}: {e}", file=sys.stderr)
                return False
            print(f"Opplasting feilet (forsøk {attempt}/{attempts}): {e}", file=sys.stderr)
            if attempt < attempts:
                time.sleep(delay)
                delay = min(delay * 2, 120.0)
    return False


def process_job(job: dict, client: ApiClient, backend_name: str | None,
                worker_id: str = "") -> None:
    jid = job["id"]
    print(f"\n=== Analyse #{jid}: {job['repo_url']}@{job['ref']} ===")
    payload: dict = {"status": "failed", "worker_id": worker_id}
    beat = Heartbeat(client, worker_id, jid)
    with tempfile.TemporaryDirectory(prefix=f"greencode-{jid}-") as tmp:
        src = Path(tmp) / "src"
        try:
            _check_job(job)
            _clone(job["repo_url"], job["ref"], src)
            payload["commit_sha"] = _git("rev-parse", "HEAD", cwd=src)
            if job.get("setup"):
                print(f"Setup (måles ikke): {job['setup']}")
                _run_once(job["setup"], src, SETUP_TIMEOUT_SECONDS)
            backend = pick_backend(backend_name)
            result = measure_command(
                job["command"], backend, cwd=src, iterations=job["iterations"],
                warmup=int(os.environ.get("GREENCODE_WARMUP", "2")),
                idle_seconds=float(os.environ.get("GREENCODE_IDLE_SECONDS", "10")),
                between=beat,
            )
            payload.update(result.as_payload())
            payload["status"] = "done"
            payload["meta"] = {"worker_version": __version__, "host": socket.gethostname()}
            print(result.describe())
        except (CommandFailed, subprocess.CalledProcessError, subprocess.TimeoutExpired,
                RuntimeError) as e:
            payload["error"] = str(e)[-5000:]
            print(f"Feilet: {e}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 – workeren skal aldri dø på én jobb
            payload["error"] = f"Uventet feil i workeren ({type(e).__name__}): {e}"[-5000:]
            print(f"Uventet feil: {e!r}", file=sys.stderr)
    if submit_with_retry(client, jid, payload):
        print(f"Resultat for #{jid} lastet opp ({payload['status']}).")
    else:
        print(f"Resultatet for #{jid} ble ikke lastet opp. Jobben settes tilbake i kø "
              "av serveren etter en time uten livstegn.", file=sys.stderr)


def cmd_run(args: argparse.Namespace) -> int:
    _make_non_dumpable()
    try:
        client = ApiClient(_env("GREENCODE_API_URL"), _env("GREENCODE_WORKER_TOKEN"))
    except ValueError as e:
        sys.exit(str(e))
    worker_id = os.environ.get("GREENCODE_WORKER_ID", socket.gethostname())
    poll = float(os.environ.get("GREENCODE_POLL_SECONDS", "15"))
    print(f"Worker {worker_id} spør {client.base_url} hvert {poll:.0f}. sekund.")
    while True:
        try:
            job = client.claim(worker_id)
        except ApiError as e:
            print(f"API-feil: {e}", file=sys.stderr)
            job = None
            if args.once:
                return 1
        if job:
            process_job(job, client, args.backend, worker_id)
        elif args.once:
            print("Ingen jobber i køen.")
            return 0
        if args.once:
            return 0
        if not job:
            time.sleep(poll)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="greencode-worker", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info", help="vis målebackends").set_defaults(func=cmd_info)

    m = sub.add_parser("measure", help="mål en kommando lokalt")
    m.add_argument("command")
    m.add_argument("-n", "--iterations", type=int, default=10)
    m.add_argument("--warmup", type=int, default=2)
    m.add_argument("--idle", type=float, default=10.0, help="sekunder tomgangsmåling")
    m.add_argument("--cwd")
    m.add_argument("--backend", choices=["rapl", "estimate"])
    m.add_argument("--json", action="store_true", help="skriv rådata som JSON")
    m.set_defaults(func=cmd_measure)

    r = sub.add_parser("run", help="hent og kjør jobber fra API-et")
    r.add_argument("--once", action="store_true", help="kjør maks én jobb og avslutt")
    r.add_argument("--backend", choices=["rapl", "estimate"])
    r.set_defaults(func=cmd_run)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
