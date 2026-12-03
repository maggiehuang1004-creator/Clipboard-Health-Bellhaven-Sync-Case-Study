"""Thin client for the CRM sandbox API (accounts and contacts).

Reads are retried on transient failures. Updates (PATCH) are retried too because
re-sending the same field values is harmless. Creates (POST) are never retried
automatically: a timeout may hide a successful create, so the caller checks for
an existing record before trying again.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

MUTABLE_FIELDS = (
    "name", "parent_id", "status", "note", "care_type", "phone",
    "billing_street", "billing_city", "billing_state", "billing_zip",
    "chow_current_account", "duplicate_of_account",
)
VALID_STATUSES = ("Active", "Inactive", "Needs Review")
_RETRYABLE = (429, 500, 502, 503, 504)


class CRMError(RuntimeError):
    def __init__(self, method: str, path: str, status: int | None, detail: Any):
        self.method, self.path, self.status, self.detail = method, path, status, detail
        super().__init__(f"{method} {path} -> {status if status is not None else 'network error'}: {detail}")


class CRMClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 30, retries: int = 3,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not token:
            raise CRMError("-", "-", None, "CRM_API_TOKEN is not set (copy .env.example to .env)")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._retries = retries
        self._sleep = sleep

    # ------------------------------------------------------------------ transport
    def _request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> Any:
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        attempts = 1 if method == "POST" else self._retries
        last: CRMError | None = None
        for attempt in range(1, attempts + 1):
            request = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": "Bearer " + self._token,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "ownership-sync/1.0",
            })
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as response:
                    raw = response.read().decode("utf-8")
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                try:
                    detail = json.loads(raw).get("detail", raw)
                except (ValueError, AttributeError):
                    detail = raw
                last = CRMError(method, path, exc.code, detail)
                if exc.code not in _RETRYABLE:
                    raise last from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = CRMError(method, path, None, str(exc))
            if attempt < attempts:
                self._sleep(1.5 ** attempt)
        assert last is not None
        raise last

    def _list(self, path: str) -> list[dict]:
        rows: list[dict] = []
        page = 1
        while True:
            payload = self._request("GET", path, params={"page": page, "page_size": 200})
            batch = payload.get("data", [])
            rows.extend(batch)
            if not batch or len(rows) >= int(payload.get("total", 0)):
                return rows
            page += 1

    # ------------------------------------------------------------------ API
    def me(self) -> dict:
        return self._request("GET", "/me")

    def list_accounts(self) -> list[dict]:
        return self._list("/accounts")

    def list_contacts(self) -> list[dict]:
        return self._list("/contacts")

    def get_account(self, account_id: str) -> dict:
        return self._request("GET", f"/accounts/{urllib.parse.quote(account_id, safe='')}")

    def update_account(self, account_id: str, fields: dict) -> dict:
        unknown = set(fields) - set(MUTABLE_FIELDS)
        if unknown:
            raise CRMError("PATCH", f"/accounts/{account_id}", None, f"not a mutable field: {sorted(unknown)}")
        return self._request("PATCH", f"/accounts/{urllib.parse.quote(account_id, safe='')}", body=fields)

    def create_account(self, fields: dict) -> dict:
        return self._request("POST", "/accounts", body=fields)
