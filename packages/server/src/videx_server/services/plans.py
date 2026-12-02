"""Preview plans, signed preview envelopes, and commit-time revalidation (docs/API.md
section 7).

A planner computes a ``Plan`` from parameters and resolutions against current state. The
preview endpoint signs ready plans; a commit verifies the token, recomputes the plan inside
the write transaction, and applies it only if both the proposal and the relevant-state
digests still match what was reviewed.
"""

import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pydantic import BaseModel, JsonValue
from sqlalchemy.orm import Session

from videx_contracts import API_VERSION
from videx_contracts.api.previews import (
    PREVIEW_TTL_SECONDS,
    Conflict,
    PreviewAction,
    PreviewEnvelope,
    PreviewStatus,
)
from videx_contracts.common import ApiWarning, format_timestamp
from videx_server.errors import ApiError
from videx_server.previews.tokens import TokenSigner
from videx_server.receipts.canonical import sha256_hex

PREVIEW_TTL = timedelta(seconds=PREVIEW_TTL_SECONDS)
ACTION_VERSION = 1


@dataclass
class Plan:
    action: PreviewAction
    status: PreviewStatus
    proposal: dict[str, JsonValue]
    state: JsonValue
    conflicts: list[Conflict] = field(default_factory=list[Conflict])
    warnings: list[ApiWarning] = field(default_factory=list[ApiWarning])
    apply: Callable[[], BaseModel] | None = None
    # Extra signed claims (rename previews bind fingerprint and basenames).
    claims: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


def parse_timestamp(value: JsonValue) -> datetime:
    if not isinstance(value, str):
        raise ApiError(400, "invalid_preview_token", "The preview token is invalid.")
    return datetime.fromisoformat(value)


def envelope(
    signer: TokenSigner,
    plan: Plan,
    now: datetime,
    parameters: JsonValue,
    resolutions: JsonValue,
) -> PreviewEnvelope:
    expires = now + PREVIEW_TTL
    token: str | None = None
    if plan.status == "ready":
        token = signer.sign(
            {
                "purpose": "preview",
                "api_version": API_VERSION,
                "action": plan.action,
                "action_version": ACTION_VERSION,
                "preview_id": secrets.token_hex(16),
                "issued_at": format_timestamp(now),
                "expires_at": format_timestamp(expires),
                "parameters": parameters,
                "resolutions": resolutions,
                "proposal_digest": sha256_hex(plan.proposal),
                "state_digest": sha256_hex(plan.state),
                **plan.claims,
            }
        )
    return PreviewEnvelope.model_construct(
        action=plan.action,
        status=plan.status,
        issued_at=now,
        expires_at=expires,
        preview_token=token,
        proposal=plan.proposal,
        conflicts=plan.conflicts,
        warnings=plan.warnings,
    )


def verify_preview(
    signer: TokenSigner, token: str, action: str, now: datetime
) -> dict[str, JsonValue]:
    """Signature, purpose, action, and expiry checks for starting new work."""
    claims = signer.verify(token, "preview")
    if claims.get("action") != action or claims.get("action_version") != ACTION_VERSION:
        raise ApiError(
            400, "preview_action_mismatch", "The preview token is for a different action."
        )
    expires_at = parse_timestamp(claims.get("expires_at"))
    if now >= expires_at:
        raise ApiError(
            410,
            "preview_expired",
            "The preview expired; refresh it and confirm again.",
            {"expires_at": format_timestamp(expires_at)},
        )
    return claims


def stale(action: str, dependencies: list[str]) -> ApiError:
    return ApiError(
        409,
        "preview_stale",
        "The catalog changed after the preview; refresh it and confirm again.",
        {"action": action, "changed_dependencies": list(dependencies)},
    )


def ensure_current(claims: dict[str, JsonValue], plan: Plan) -> None:
    changed: list[str] = []
    if plan.status != "ready":
        changed.append("status")
    if claims.get("proposal_digest") != sha256_hex(plan.proposal):
        changed.append("proposal")
    if claims.get("state_digest") != sha256_hex(plan.state):
        changed.append("state")
    if changed:
        raise stale(plan.action, changed)


def commit(
    signer: TokenSigner,
    session: Session,
    token: str,
    action: str,
    now: datetime,
    planner: Callable[[Session, dict[str, JsonValue]], Plan],
) -> BaseModel:
    claims = verify_preview(signer, token, action, now)
    plan = planner(session, claims)
    ensure_current(claims, plan)
    assert plan.apply is not None
    return plan.apply()
