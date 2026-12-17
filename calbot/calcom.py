"""A small async client for the cal.com v2 REST API.

Only the endpoints the assistant needs are wrapped. Each endpoint family pins
the `cal-api-version` header the docs require; without it cal.com silently
falls back to an older response shape.

Docs: https://cal.com/docs/api-reference/v2
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)

BOOKINGS_API_VERSION = "2024-08-13"
SLOTS_API_VERSION = "2024-09-04"
EVENT_TYPES_API_VERSION = "2024-06-14"

_RETRY_STATUSES = {429, 502, 503, 504}


class CalAPIError(Exception):
    """A cal.com request failed. `message` is safe to show to the user / model."""

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None,
                 details: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.details = details

    def __str__(self) -> str:
        prefix = f"cal.com {self.status_code}" if self.status_code else "cal.com"
        return f"{prefix}: {self.message}"


def _error_from_response(resp: httpx.Response) -> CalAPIError:
    message = resp.reason_phrase or "request failed"
    code = None
    details = None
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            message = err.get("message") or message
            code = err.get("code")
            details = err.get("details")
        elif isinstance(err, str):
            message = err
        elif isinstance(body.get("message"), str):
            message = body["message"]
    if resp.status_code == 401:
        message = "cal.com rejected the API key (401). Check CAL_API_KEY. " + str(message)
    elif resp.status_code == 403:
        message = "cal.com says this API key isn't allowed to do that (403). " + str(message)
    return CalAPIError(str(message), status_code=resp.status_code, code=code, details=details)


class CalClient:
    """Thin async wrapper around the cal.com v2 API."""

    def __init__(self, api_key: str, base_url: str = "https://api.cal.com/v2", *,
                 http: httpx.AsyncClient | None = None, timeout: float = 20.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(timeout=timeout)
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "calbot/1.0",
        }

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def _request(self, method: str, path: str, *, api_version: str | None = None,
                       params: dict[str, Any] | None = None, json: Any = None) -> Any:
        headers = dict(self._headers)
        if api_version:
            headers["cal-api-version"] = api_version
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        url = f"{self._base_url}{path}"
        # Retry transient failures. Writes are only retried on 429 (request was rejected,
        # not processed), so a booking can never be created twice.
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                resp = await self._http.request(method, url, headers=headers, params=clean_params, json=json)
            except httpx.TimeoutException as exc:
                if method == "GET" and attempt < attempts:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                raise CalAPIError("cal.com took too long to respond. Please try again.") from exc
            except httpx.HTTPError as exc:
                if method == "GET" and attempt < attempts:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                raise CalAPIError(f"Couldn't reach cal.com ({exc.__class__.__name__}).") from exc

            retryable = resp.status_code == 429 or (method == "GET" and resp.status_code in _RETRY_STATUSES)
            if retryable and attempt < attempts:
                delay = float(resp.headers.get("retry-after", 0) or 0) or 0.6 * attempt
                await asyncio.sleep(min(delay, 5.0))
                continue
            if resp.status_code >= 400:
                err = _error_from_response(resp)
                log.warning("cal.com %s %s -> %s %s", method, path, resp.status_code, err.message)
                raise err
            if not resp.content:
                return None
            body = resp.json()
            if isinstance(body, dict) and body.get("status") == "error":
                err = body.get("error") or {}
                raise CalAPIError(err.get("message", "cal.com returned an error"), code=err.get("code"))
            return body
        raise CalAPIError("cal.com request failed after retries.")  # pragma: no cover

    # ── Profile & event types ───────────────────────────────────────────────

    async def get_me(self) -> dict[str, Any]:
        body = await self._request("GET", "/me")
        return body.get("data", body)

    async def list_event_types(self) -> list[dict[str, Any]]:
        body = await self._request("GET", "/event-types", api_version=EVENT_TYPES_API_VERSION)
        data = body.get("data", [])
        # Older shapes nested the list; be tolerant.
        if isinstance(data, dict):
            data = data.get("eventTypes") or data.get("eventTypeGroups") or []
        return list(data)

    # ── Availability ─────────────────────────────────────────────────────────

    async def get_slots(self, *, event_type_id: int, start_utc: str, end_utc: str, time_zone: str,
                        duration: int | None = None,
                        booking_uid_to_reschedule: str | None = None) -> dict[str, list[dict[str, Any]]]:
        """Available slots grouped by date: {"2026-12-17": [{"start": "...+offset"}, ...]}."""
        body = await self._request(
            "GET", "/slots", api_version=SLOTS_API_VERSION,
            params={
                "eventTypeId": event_type_id,
                "start": start_utc,
                "end": end_utc,
                "timeZone": time_zone,
                "duration": duration,
                "bookingUidToReschedule": booking_uid_to_reschedule,
            },
        )
        data = body.get("data", {}) if isinstance(body, dict) else {}
        out: dict[str, list[dict[str, Any]]] = {}
        for day, slots in (data or {}).items():
            norm = []
            for s in slots or []:
                if isinstance(s, str):
                    norm.append({"start": s})
                elif isinstance(s, dict) and s.get("start"):
                    norm.append(s)
            out[day] = norm
        return out

    # ── Bookings ─────────────────────────────────────────────────────────────

    async def list_bookings(self, *, status: list[str] | None = None, after_start: str | None = None,
                            before_end: str | None = None, attendee_email: str | None = None,
                            attendee_name: str | None = None, take: int = 100, skip: int = 0,
                            sort_start: str = "asc") -> list[dict[str, Any]]:
        body = await self._request(
            "GET", "/bookings", api_version=BOOKINGS_API_VERSION,
            params={
                "status": ",".join(status) if status else None,
                "afterStart": after_start,
                "beforeEnd": before_end,
                "attendeeEmail": attendee_email,
                "attendeeName": attendee_name,
                "take": take,
                "skip": skip,
                "sortStart": sort_start,
            },
        )
        return list(body.get("data", []) or [])

    async def get_booking(self, uid: str) -> dict[str, Any]:
        body = await self._request("GET", f"/bookings/{uid}", api_version=BOOKINGS_API_VERSION)
        data = body.get("data", body)
        if isinstance(data, list):  # a recurring booking uid returns every occurrence
            if not data:
                raise CalAPIError(f"No booking found with id {uid}.", status_code=404)
            return data[0]
        return data

    async def create_booking(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = await self._request("POST", "/bookings", api_version=BOOKINGS_API_VERSION, json=payload)
        data = body.get("data", body)
        if isinstance(data, list):  # recurring event type → one booking per occurrence
            return data[0] if data else {}
        return data

    async def cancel_booking(self, uid: str, reason: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if reason:
            payload["cancellationReason"] = reason
        body = await self._request("POST", f"/bookings/{uid}/cancel", api_version=BOOKINGS_API_VERSION,
                                   json=payload)
        data = (body or {}).get("data", body) if isinstance(body, dict) else body
        if isinstance(data, list):
            return data[0] if data else {}
        return data or {}

    async def reschedule_booking(self, uid: str, start_utc: str, reason: str | None = None,
                                 rescheduled_by: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"start": start_utc}
        if reason:
            payload["reschedulingReason"] = reason
        if rescheduled_by:
            payload["rescheduledBy"] = rescheduled_by
        body = await self._request("POST", f"/bookings/{uid}/reschedule", api_version=BOOKINGS_API_VERSION,
                                   json=payload)
        data = body.get("data", body)
        if isinstance(data, list):
            return data[0] if data else {}
        return data
