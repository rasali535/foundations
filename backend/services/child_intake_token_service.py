import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from motor.motor_asyncio import AsyncIOMotorDatabase


CHILD_INTAKE_TOKEN_TTL_HOURS = max(
    1, int(os.environ.get("CHILD_INTAKE_TOKEN_TTL_HOURS", "72"))
)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class ChildIntakeTokenService:
    """Cryptographically secure, expiring, single-use tokens authorising a guardian
    to submit clinical intake for a specific registered minor without exposing
    predictable child IDs or clinical information in URLs."""

    @staticmethod
    async def issue(
        db: AsyncIOMotorDatabase,
        guardian_client_id: str,
        dependent_client_id: str,
        organisation_id: Optional[str] = None,
        ttl_hours: Optional[int] = None,
    ) -> str:
        raw_token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        ttl = ttl_hours if ttl_hours is not None else CHILD_INTAKE_TOKEN_TTL_HOURS
        expires_at = now + timedelta(hours=ttl)
        await db.child_intake_tokens.insert_one(
            {
                "token_hash": _hash_token(raw_token),
                "guardian_client_id": str(guardian_client_id),
                "dependent_client_id": str(dependent_client_id),
                "organisation_id": str(organisation_id) if organisation_id else None,
                "created_at": now.isoformat(),
                "expires_at": expires_at.isoformat(),
                "used_at": None,
            }
        )
        return raw_token

    @staticmethod
    async def verify(
        db: AsyncIOMotorDatabase,
        raw_token: Optional[str],
        guardian_client_id: str,
        expected_dependent_client_id: Optional[str] = None,
        expected_organisation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate a child intake token without consuming it yet."""
        token_str = str(raw_token or "").strip()
        if not token_str:
            raise ValueError(
                "A valid child intake authorisation token is required to submit intake for a registered child."
            )

        token_hash = _hash_token(token_str)
        doc = await db.child_intake_tokens.find_one({"token_hash": token_hash}, {"_id": 0})
        if not doc:
            raise ValueError("Invalid child intake authorisation token.")

        if doc.get("used_at") is not None:
            raise ValueError(
                "This child intake link has already been used. Please request a new link via WhatsApp."
            )

        now = datetime.now(timezone.utc)
        raw_exp = doc.get("expires_at")
        try:
            exp_dt = (
                raw_exp
                if isinstance(raw_exp, datetime)
                else datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00"))
            )
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        except Exception:
            raise ValueError("Invalid child intake authorisation token.")

        if exp_dt <= now:
            raise ValueError(
                "This child intake link has expired. Please request a new link via WhatsApp."
            )

        if str(doc.get("guardian_client_id") or "") != str(guardian_client_id):
            raise ValueError(
                "This child intake link is not authorised for the guardian account provided."
            )

        if (
            expected_dependent_client_id
            and str(doc.get("dependent_client_id") or "") != str(expected_dependent_client_id)
        ):
            raise ValueError(
                "This child intake link does not match the specified child record."
            )

        token_org = doc.get("organisation_id") or None
        req_org = str(expected_organisation_id) if expected_organisation_id else None
        if token_org != req_org:
            raise ValueError(
                "This child intake link does not match the corporate organisation for this form."
            )

        return doc

    @staticmethod
    async def consume(db: AsyncIOMotorDatabase, raw_token: str) -> Dict[str, Any]:
        """Atomically claim a validated token as single-use."""
        token_hash = _hash_token(str(raw_token).strip())
        now = datetime.now(timezone.utc)
        claimed = await db.child_intake_tokens.find_one_and_update(
            {"token_hash": token_hash, "used_at": None},
            {"$set": {"used_at": now.isoformat()}},
            return_document=True,
        )
        if not claimed:
            raise ValueError(
                "This child intake link has already been used. Please request a new link via WhatsApp."
            )
        claimed.pop("_id", None)
        return claimed

    @staticmethod
    async def release(db: AsyncIOMotorDatabase, raw_token: str) -> None:
        """Roll back single-use claim if intake persistence fails."""
        token_hash = _hash_token(str(raw_token).strip())
        await db.child_intake_tokens.update_one(
            {"token_hash": token_hash},
            {"$set": {"used_at": None}},
        )

    @staticmethod
    async def verify_and_consume(
        db: AsyncIOMotorDatabase,
        raw_token: Optional[str],
        guardian_client_id: str,
        expected_dependent_client_id: Optional[str] = None,
        expected_organisation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        await ChildIntakeTokenService.verify(
            db,
            raw_token=raw_token,
            guardian_client_id=guardian_client_id,
            expected_dependent_client_id=expected_dependent_client_id,
            expected_organisation_id=expected_organisation_id,
        )
        return await ChildIntakeTokenService.consume(db, str(raw_token))
