"""Opt-in polling of Setmore v2 for explicit appointment outcomes.

Setmore does not currently expose a documented webhook in the API reference.
This adapter polls the read-only booking endpoint. It is disabled until the
existing v1 appointment keys have been verified against the v2 booking API.
"""
import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import requests

from models import BookingStatusUpdateRequest
from services.booking_service import BookingService

TOKEN_URL = "https://developer.setmore.com/api/v2/o/oauth2/token"
API_BASE = "https://developer.setmore.com/api/v2"
_TOKEN: Dict[str, Any] = {"value": None, "expires_at": 0.0}


async def _get_json(url: str, **kwargs) -> Dict[str, Any]:
    def run():
        response = requests.get(url, timeout=15, **kwargs)
        response.raise_for_status()
        return response.json()
    payload = await asyncio.to_thread(run)
    if not isinstance(payload, dict):
        raise ValueError("Setmore returned a malformed response")
    return payload


async def _access_token() -> str:
    if _TOKEN["value"] and time.time() < float(_TOKEN["expires_at"] or 0):
        return str(_TOKEN["value"])
    refresh = (os.environ.get("SETMORE_REFRESH_TOKEN") or "").strip()
    if not refresh:
        raise ValueError("SETMORE_REFRESH_TOKEN is not configured")
    payload = await _get_json(TOKEN_URL, params={"refreshToken": refresh})
    token = ((payload.get("data") or {}).get("token") or {})
    value = token.get("access_token")
    if not value:
        raise ValueError("Setmore v2 token response did not contain an access token")
    expires_in = max(int(token.get("expires_in") or 3600), 120)
    _TOKEN.update(value=value, expires_at=time.time() + expires_in - 60)
    return str(value)


class SetmoreOutcomeSync:
    @staticmethod
    async def reconcile_due(db, limit: int = 50) -> int:
        enabled = (os.environ.get("SETMORE_STATUS_SYNC_V2") or "").strip().lower()
        if enabled not in {"1", "true", "yes", "on"}:
            return 0
        if not (os.environ.get("SETMORE_REFRESH_TOKEN") or "").strip():
            return 0

        now = datetime.now(timezone.utc)
        stale_before = (now - timedelta(minutes=14)).isoformat()
        query = {
            "status": "confirmed",
            "setmore_appointment_id": {"$exists": True, "$nin": [None, ""]},
            "$or": [
                {"setmore_status_checked_at": {"$exists": False}},
                {"setmore_status_checked_at": {"$lt": stale_before}},
            ],
        }
        rows = await db.bookings.find(query, {"_id": 0}).sort("setmore_status_checked_at", 1).limit(limit).to_list(limit)
        if not rows:
            return 0

        token = await _access_token()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        updated = 0
        for booking in rows:
            appointment_id = str(booking.get("setmore_appointment_id") or "").strip()
            if not appointment_id:
                continue
            try:
                payload = await _get_json(f"{API_BASE}/bookings/{appointment_id}", headers=headers)
                external = payload.get("data") or {}
                if not isinstance(external, dict):
                    raise ValueError("Setmore booking response was malformed")
            except Exception as exc:
                await db.bookings.update_one(
                    {"id": booking["id"], "status": "confirmed"},
                    {"$set": {"setmore_status_sync_error": exc.__class__.__name__}},
                )
                logging.warning("SETMORE_OUTCOME poll_failed booking_id=%s error=%s", booking.get("id"), exc.__class__.__name__)
                continue

            external_status = str(external.get("status") or "").strip().upper()
            external_label = str(external.get("label") or "").strip().upper().replace("-", "_").replace(" ", "_")
            target_status = None
            if external_status == "CANCELLED":
                target_status = "cancelled"
            elif external_label in {"NO_SHOW", "DID_NOT_ATTEND", "DID_NOT_SHOW"}:
                target_status = "no_show"
            elif external_label in {"COMPLETED", "COMPLETE", "DONE"}:
                try:
                    external_end = datetime.fromisoformat(str(external.get("end_at") or "").replace("Z", "+00:00"))
                    if external_end.tzinfo is None:
                        external_end = external_end.replace(tzinfo=timezone.utc)
                    if external_end <= now:
                        target_status = "completed"
                except (TypeError, ValueError):
                    target_status = None

            if target_status:
                _, error = await BookingService.update_booking_status(
                    db,
                    booking_id=booking["id"],
                    request=BookingStatusUpdateRequest(status=target_status, send_notifications=False),
                    actor_id="setmore_sync",
                    actor_name="Setmore Status Sync",
                )
                if error:
                    await db.bookings.update_one(
                        {"id": booking["id"]},
                        {"$set": {
                            "setmore_status_sync_error": str(error)[:240],
                            "setmore_external_status": external_status or None,
                            "setmore_external_label": external_label or None,
                            "setmore_status_checked_at": now.isoformat(),
                        }},
                    )
                    continue
                updated += 1

            await db.bookings.update_one(
                {"id": booking["id"]},
                {"$set": {
                    "setmore_external_status": external_status or None,
                    "setmore_external_label": external_label or None,
                    "setmore_status_checked_at": now.isoformat(),
                    "setmore_status_sync_error": None,
                }},
            )
        return updated
