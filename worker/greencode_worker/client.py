"""Liten HTTP-klient mot green-code-API-et. Bare standardbiblioteket."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Optional
from urllib.parse import urlsplit

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class ApiError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib sender Authorization-headeren videre ved videresending, også til
    en annen vert. Derfor følger vi aldri videresendinger."""

    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


class ApiClient:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0) -> None:
        parts = urlsplit(base_url)
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS):
            raise ValueError(f"API-adressen må bruke https:// (fikk {base_url!r}). "
                             "http:// er bare lov mot localhost.")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _post(self, path: str, body: dict[str, Any]) -> Optional[dict[str, Any]]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.token}",
                     "User-Agent": "greencode-worker/0.1"},
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                if resp.status == 204:
                    return None
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            if 300 <= e.code < 400:
                raise ApiError(f"Serveren svarte med videresending ({e.code}) til "
                               f"{e.headers.get('Location', '?')}. Workeren følger ikke "
                               "videresendinger, siden tokenet da kunne havnet hos en annen "
                               "server. Sjekk GREENCODE_API_URL.", status=e.code) from e
            detail = e.read().decode(errors="replace")[:500]
            raise ApiError(f"{e.code} fra {path}: {detail}", status=e.code) from e
        except urllib.error.URLError as e:
            raise ApiError(f"Får ikke kontakt med {self.base_url}: {e.reason}") from e

    def claim(self, worker_id: str) -> Optional[dict[str, Any]]:
        return self._post("/api/v1/worker/claim", {"worker_id": worker_id})

    def heartbeat(self, worker_id: str, analysis_id: Optional[int] = None) -> None:
        self._post("/api/v1/worker/heartbeat",
                   {"worker_id": worker_id, "analysis_id": analysis_id})

    def submit(self, analysis_id: int, payload: dict[str, Any]) -> Optional[dict[str, Any]]:
        return self._post(f"/api/v1/worker/analyses/{analysis_id}/result", payload)
