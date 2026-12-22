"""Confirmed actions: previewing what one would change, and applying it."""

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from videx_contracts.api import previews as p
from videx_server.api.v1.common import validation_failure
from videx_server.services import actions
from videx_server.web.forms import Form, build, field_error
from videx_server.web.requests import checked_form, local_path, see_other, services_of
from videx_server.web.session import BrowserUser
from videx_server.web.templating import render

router = APIRouter()


def _action_parameters(form: Form) -> tuple[str, dict[str, Any]]:
    action = form.get("action") or ""
    file_id = form.integer("file_id")
    match action:
        case "replace":
            return action, {
                "old_file_id": file_id,
                "replacement_file_id": form.integer("replacement_file_id"),
            }
        case "keep_encode_supersede_source":
            return action, {"file_id": file_id}
        case "correct_fingerprint" | "complete_fingerprint":
            confirm = (
                "same_bytes_confirmed" if action == "correct_fingerprint" else "same_file_confirmed"
            )
            return action, {
                "file_id": file_id,
                "fingerprint": {
                    "hash_algorithm": "blake3",
                    "full_hash": (form.get("full_hash") or "").strip(),
                    "byte_size": form.integer("byte_size"),
                },
                confirm: form.get("confirmed") == "1",
            }
        case "merge_provisional":
            return action, {
                "provisional_file_id": file_id,
                "survivor_file_id": form.reference("survivor_file_id"),
                "same_file_confirmed": form.get("confirmed") == "1",
            }
        case "merge_video":
            return action, {
                "duplicate_video_id": form.integer("video_id"),
                "survivor_video_id": form.reference("survivor_video_id"),
                "same_video_confirmed": form.get("confirmed") == "1",
            }
        case _:
            raise field_error("action", "unknown action")


def _resolutions(form: Form) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key in form.all("conflict_key"):
        choice = form.get(f"choice:{key}")
        if not choice:
            continue
        entry: dict[str, Any] = {"key": key, "choice": choice}
        if choice == "value":
            raw = form.get(f"value:{key}") or "null"
            try:
                entry["value"] = json.loads(raw)
            except ValueError as exc:
                raise field_error(key, "enter the value as JSON") from exc
        out.append(entry)
    return out


async def preview_page(
    request: Request,
    user: BrowserUser,
    action: str,
    parameters: dict[str, Any],
    resolutions: list[dict[str, Any]],
    *,
    back: str,
    cancel: str,
    form_fields: list[tuple[str, str]],
) -> Response:
    """The review page of a confirmed action; ``form_fields`` rebuild it with chosen values."""
    try:
        body = actions.ACTION_REQUEST.validate_python(
            {"action": action, "parameters": parameters, "resolutions": resolutions},
            strict=False,
        )
    except ValidationError as exc:
        raise validation_failure(exc) from exc
    preview = await run_in_threadpool(actions.preview_action, services_of(request), body)
    return render(
        request,
        "preview.html",
        user,
        {"preview": preview, "back": back, "cancel": cancel, "form_fields": form_fields},
    )


@router.post("/actions/preview")
async def action_preview(request: Request) -> Response:
    user, form = await checked_form(request)
    action, parameters = _action_parameters(form)
    back = local_path(form.get("back"), "/files")
    return await preview_page(
        request,
        user,
        action,
        parameters,
        _resolutions(form),
        back=back,
        cancel=back,
        form_fields=[
            (k, v)
            for k, v in form.items()
            if k not in ("csrf_token", "operation_id")
            and not k.startswith(("choice:", "value:", "conflict_key"))
        ],
    )


@router.post("/actions/commit")
async def action_commit(request: Request) -> Response:
    _, form = await checked_form(request)
    command = build(
        p.ActionCommit,
        {
            "operation_id": form.get("operation_id") or "",
            "preview_token": form.get("preview_token") or "",
        },
    )
    services = services_of(request)
    action, outcome = await run_in_threadpool(actions.commit_action, services, command)
    if action == "merge_video":
        # The page the merge started from belonged to the removed video.
        return see_other(f"/videos/{outcome.result(p.VideoMergeResult).survivor_video_id}")
    return see_other(local_path(form.get("back"), "/files"))
