"""Kjører en kommando under måling: tomgang, oppvarming, målte kjøringer."""

from __future__ import annotations

import os
import signal
import statistics
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .energy import EnergyBackend, Measurement


class CommandFailed(RuntimeError):
    pass


@dataclass
class MeasureResult:
    backend: str
    precision: str
    idle_watts: float
    runs: list[Measurement] = field(default_factory=list)

    def net_joules(self) -> list[float]:
        return [max(r.joules - self.idle_watts * r.seconds, 0.0) for r in self.runs]

    def as_payload(self) -> dict:
        return {
            "backend": self.backend,
            "precision": self.precision,
            "idle_watts": round(self.idle_watts, 4),
            "runs": [asdict(r) for r in self.runs],
        }

    def describe(self) -> str:
        net = self.net_joules()
        secs = [r.seconds for r in self.runs]
        med = statistics.median(net)
        spread = (statistics.stdev(net) / statistics.fmean(net) * 100
                  if len(net) > 1 and statistics.fmean(net) > 0 else 0.0)
        return (f"backend={self.backend} ({self.precision})  tomgang={self.idle_watts:.2f} W\n"
                f"netto energi (median): {med:.2f} J  ±{spread:.1f} %\n"
                f"kjøretid (median):     {statistics.median(secs):.3f} s\n"
                f"kjøringer:             {len(self.runs)}")


# Miljøvariabler målt kode får se. Alt annet (tokens, API-adresse, DATABASE_URL)
# holdes unna, så et repo ikke kan lese hemmelighetene til workeren fra miljøet.
_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "TMPDIR",
                  "USER", "LOGNAME", "SHELL")
_STDERR_TAIL_BYTES = 2000


def safe_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("HOME", tempfile.gettempdir())
    env.update(extra or {})
    return env


def _kill_group(proc: subprocess.Popen) -> None:
    """Dreper kommandoen og alt den har startet. Prosesser som blir hengende
    igjen i bakgrunnen ville ellers brukt strøm under de neste målingene."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _run_once(command: str, cwd: Optional[Path], timeout: float) -> None:
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(command, shell=True, cwd=cwd, env=safe_env(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=err, start_new_session=True)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            proc.wait()
            raise CommandFailed(f"Kommandoen nådde tidsgrensen på {timeout:.0f} s og ble stoppet. "
                                "Gjør kommandoen raskere, eller del den opp.") from None
        finally:
            _kill_group(proc)
        if code != 0:
            size = err.seek(0, os.SEEK_END)
            err.seek(max(0, size - _STDERR_TAIL_BYTES))
            tail = err.read().decode(errors="replace")
            raise CommandFailed(f"Kommandoen avsluttet med kode {code}:\n{tail}")


def measure_idle(backend: EnergyBackend, seconds: float) -> float:
    """Gjennomsnittlig effekt i watt uten last."""
    if seconds <= 0 or backend.precision == "estimate":
        return 0.0
    backend.start()
    time.sleep(seconds)
    m = backend.stop()
    return m.joules / m.seconds


def measure_command(command: str, backend: EnergyBackend, *, cwd: Optional[Path] = None,
                    iterations: int = 10, warmup: int = 2, idle_seconds: float = 10.0,
                    timeout: float = 600.0, log=print,
                    between: Optional[Callable[[], None]] = None) -> MeasureResult:
    """`between` kalles mellom kjøringene, aldri mens målevinduet er åpent.
    Workeren bruker det til livstegn, så nettverkstrafikken ikke havner i målingen."""
    tick = between or (lambda: None)
    log(f"Måler tomgang i {idle_seconds:.0f} s …")
    idle = measure_idle(backend, idle_seconds)
    for i in range(warmup):
        tick()
        log(f"Oppvarming {i + 1}/{warmup}")
        _run_once(command, cwd, timeout)
    result = MeasureResult(backend=backend.name, precision=backend.precision, idle_watts=idle)
    for i in range(iterations):
        tick()
        backend.start()
        _run_once(command, cwd, timeout)
        m = backend.stop()
        result.runs.append(m)
        log(f"Kjøring {i + 1}/{iterations}: {m.joules:.2f} J på {m.seconds:.3f} s")
    return result
