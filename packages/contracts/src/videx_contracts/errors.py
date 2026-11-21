"""Error envelope and stable error codes (docs/API.md section 10)."""

from typing import Literal

from pydantic import JsonValue

from videx_contracts.common import Contract

type ErrorCode = Literal[
    "invalid_json",
    "invalid_preview_token",
    "preview_action_mismatch",
    "authentication_required",
    "invalid_credentials",
    "session_expired",
    "csrf_failed",
    "not_found",
    "operation_id_reused",
    "revision_conflict",
    "preview_stale",
    "fingerprint_exists",
    "merge_required",
    "collection_review_required",
    "origin_details_conflict",
    "cycle_detected",
    "parent_limit_exceeded",
    "invalid_action_state",
    "delete_blocked",
    "insufficient_file_identity",
    "rename_report_target_missing",
    "preview_expired",
    "validation_error",
    "invalid_cursor",
    "server_busy",
    "internal_error",
]

# Preview blocker and warning codes.
type BlockerCode = Literal[
    "assessment_ineligible",
    "video_unassigned",
    "fingerprint_mismatch",
    "identity_tag_ambiguous",
    "identity_tag_malformed",
    "descriptive_tag_conflict",
    "historical_filename_missing",
    "invalid_action_state",
    "cycle_detected",
    "parent_limit_exceeded",
]


class ErrorBody(Contract):
    code: str
    message: str
    details: dict[str, JsonValue]
    retryable: bool


class ErrorEnvelope(Contract):
    error: ErrorBody
    request_id: str
