"""HTTP client used by runner workers.  Workers never open SQLite directly."""

from __future__ import annotations

import json
from typing import Any
from urllib import error, request


class ApiError(Exception):
    def __init__(self, status: int, payload: dict[str, Any]):
        super().__init__(f"HTTP {status}: {payload}")
        self.status = status
        self.payload = payload
        self.code = payload.get("error")
        self.reason = payload.get("reason")


class Client:
    def __init__(self, base_url: str, timeout: float = 15.0, token: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.token = token if token is not None else __import__("os").environ.get("FACTORY_API_TOKEN")

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode())
        except error.HTTPError as exc:
            raw = exc.read().decode(errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"error": "http_error", "detail": raw}
            raise ApiError(exc.code, payload) from exc

    def create_work_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/work_orders", payload)

    def get_work_order(self, wo_id: str) -> dict[str, Any]:
        return self._request("GET", f"/work_orders/{wo_id}")

    def update_revision(self, wo_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/work_orders/{wo_id}/revisions", payload)

    def approve(self, wo_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/work_orders/{wo_id}/approve", payload)

    def request_changes(self, wo_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/work_orders/{wo_id}/request-changes", payload)

    def review_queue(self, **params: Any) -> dict[str, Any]:
        from urllib.parse import urlencode

        query = urlencode({k: v for k, v in params.items() if v is not None})
        return self._request("GET", "/review/queue" + (f"?{query}" if query else ""))

    def diff(self, wo_id: str, max_bytes: int | None = None) -> dict[str, Any]:
        suffix = f"?max_bytes={max_bytes}" if max_bytes is not None else ""
        return self._request("GET", f"/work_orders/{wo_id}/diff{suffix}")

    def create_run(self, wo_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/work_orders/{wo_id}/runs", payload)

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/runs/{run_id}")

    def claim(self, run_id: str, worker_id: str, lease_seconds: float) -> dict[str, Any]:
        return self._request(
            "POST", f"/runs/{run_id}/claim", {"worker_id": worker_id, "lease_seconds": lease_seconds}
        )

    def renew(self, run_id: str, worker_id: str, lease_token: int, lease_seconds: float) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/runs/{run_id}/renew",
            {"worker_id": worker_id, "lease_token": lease_token, "lease_seconds": lease_seconds},
        )

    def submit(
        self, run_id: str, worker_id: str, lease_token: int, result: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/runs/{run_id}/submit",
            {"worker_id": worker_id, "lease_token": lease_token, "result": result},
        )
