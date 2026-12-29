"""Minimal Apollo REST client.

Free calls (search, profile) are retried freely. Enrichment spends credits, so it is retried only when
Apollo certainly did not process it (HTTP 429 or a failed connection).
"""
from __future__ import annotations

import math
import time
from typing import Callable

import httpx

BASE = "https://api.apollo.io/api/v1"
ENRICH_BATCH = 10


class ApolloError(Exception):
    def __init__(self, message: str, charged_unknown: bool = False) -> None:
        super().__init__(message)
        # True when a paid request may have been processed even though we got no usable reply.
        self.charged_unknown = charged_unknown


class ApolloClient:
    def __init__(self, api_key: str, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not api_key:
            raise ApolloError("APOLLO_API_KEY is not set")
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=BASE, timeout=60, transport=transport,
            headers={"X-Api-Key": api_key, "Cache-Control": "no-cache", "User-Agent": "lead-enrichment/1.0"})

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, *, paid: bool = False, attempts: int = 4, **kwargs) -> dict:
        for attempt in range(1, attempts + 1):
            last = attempt == attempts
            try:
                response = self._http.request(method, path, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if last:
                    raise ApolloError(f"cannot reach Apollo: {type(exc).__name__}") from exc
            except httpx.HTTPError as exc:
                if paid or last:
                    raise ApolloError(f"Apollo request failed: {type(exc).__name__}", charged_unknown=paid) from exc
            else:
                if response.status_code == 200:
                    try:
                        return response.json()
                    except ValueError as exc:
                        raise ApolloError("Apollo returned a non-JSON reply", charged_unknown=paid) from exc
                server_error = response.status_code >= 500
                retryable = response.status_code == 429 or (server_error and not paid)
                if not retryable or last:
                    raise ApolloError(f"Apollo {path} returned HTTP {response.status_code}: "
                                      f"{response.text[:200]}", charged_unknown=paid and server_error)
            self._sleep(min(2 ** attempt, 30))
        raise ApolloError("unreachable")

    def credit_balance(self, attempts: int = 4) -> int:
        data = self._request("GET", "/users/api_profile", params={"include_credit_usage": "true"}, attempts=attempts)
        value = data.get("num_credits_remaining")
        if not isinstance(value, (int, float)):
            raise ApolloError("Apollo did not report a credit balance")
        return int(value)

    def credit_cycle(self, attempts: int = 4) -> tuple[str, str]:
        """Start and end of the current Apollo billing cycle, as ISO timestamps (end may be empty)."""
        data = self._request("POST", "/usage_stats/credit_usage_stats", attempts=attempts)
        cycle = data.get("current_credit_cycle") or {}
        start = cycle.get("start_date")
        if not isinstance(start, str) or not start:
            raise ApolloError("Apollo did not report a credit cycle")
        return start, str(cycle.get("end_date") or "")

    def search_people(self, filters: dict, page: int, per_page: int = 100) -> tuple[list[dict], int]:
        data = self._request("POST", "/mixed_people/api_search",
                             json={**filters, "page": page, "per_page": per_page})
        return data.get("people") or [], int(data.get("total_entries") or 0)

    def enrich(self, apollo_ids: list[str]) -> tuple[list[dict], int]:
        """Enrich up to 10 people. Returns (matches, credits consumed)."""
        if len(apollo_ids) > ENRICH_BATCH:
            raise ValueError("too many ids")
        data = self._request("POST", "/people/bulk_match", paid=True,
                             json={"details": [{"id": i} for i in apollo_ids]})
        matches = [m for m in data.get("matches") or [] if m]
        consumed = data.get("credits_consumed")
        return matches, math.ceil(consumed if consumed is not None else len(matches))
