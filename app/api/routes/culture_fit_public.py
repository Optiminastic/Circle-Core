"""Public (no-login) culture-fit questionnaire endpoints.

A candidate reaches these with the unguessable TestInvite token (kind
"culture-fit") in the URL. Unlike the IQ/assessment tests this is not graded —
HR reads the free-text and choice answers themselves — but the link is
time-boxed: `expiresAt` is stamped by HR's dashboard when the invite is sent
and enforced here, fail-closed, the same way `candidate-portals` enforces its
30-day window. A missing or past `expiresAt` both return 410, so the link can
never be treated as open-ended by omitting the field.

WRITE-ONCE — a submitted questionnaire can't be resubmitted or overwritten.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from app.api.dependencies import get_resource_service
from app.domain.registry import get_resource
from app.services.resource_service import ResourceService

router = APIRouter(prefix="/api/public/culture-fit", tags=["public-culture-fit"])

_INVITES = "test-invites"
_BANK = "culture-fit-banks"
_BANK_ID = "default"
_TERMINAL = {"Submitted"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load(service: ResourceService, token: str) -> dict[str, Any]:
    # NotFoundError -> 404, same as a bad link.
    invite = service.get(get_resource(_INVITES), token)
    if invite.get("kind") != "culture-fit":
        raise HTTPException(status_code=404, detail="Not found.")

    expires = invite.get("expiresAt")
    if not expires:
        raise HTTPException(status_code=410, detail="This link has expired.")
    try:
        expired = datetime.now(timezone.utc) > datetime.fromisoformat(str(expires))
    except ValueError:
        raise HTTPException(status_code=410, detail="This link has expired.")
    if expired:
        raise HTTPException(status_code=410, detail="This link has expired.")

    return invite


@router.get("/{token}")
def get_culture_fit(token: str, service: ResourceService = Depends(get_resource_service)) -> dict[str, Any]:
    invite = _load(service, token)

    # The exact sections/questions HR had at send time, snapshotted onto the
    # invite, so a later bank edit never changes what a live link shows.
    sections = invite.get("cultureFitSections")
    if not sections:
        banks = service.list(get_resource(_BANK))
        match = next((b for b in banks if b.get("id") == _BANK_ID), banks[0] if banks else None)
        sections = (match or {}).get("sections") or []

    return {
        "id": invite.get("id"),
        "status": invite.get("status"),
        "candidateName": invite.get("candidateName"),
        "position": invite.get("position"),
        "expiresAt": invite.get("expiresAt"),
        "submittedAt": invite.get("completedAt"),
        "sections": sections,
    }


@router.post("/{token}/submit")
def submit_culture_fit(
    token: str,
    payload: dict[str, Any] = Body(...),
    service: ResourceService = Depends(get_resource_service),
) -> dict[str, Any]:
    invite = _load(service, token)
    if invite.get("status") in _TERMINAL:
        raise HTTPException(status_code=409, detail="This questionnaire has already been submitted.")

    raw_answers = payload.get("answers")
    answers: dict[str, Any] = raw_answers if isinstance(raw_answers, dict) else {}
    # Keep only plain string answers (chosen option text, or free text) — no
    # structure the client sends is trusted beyond that.
    clean_answers = {str(k): str(v) for k, v in answers.items() if isinstance(v, (str, int, float))}

    service.patch(
        get_resource(_INVITES),
        token,
        {"answers": clean_answers, "status": "Submitted", "completedAt": _now()},
    )
    return {"ok": True, "status": "Submitted"}
