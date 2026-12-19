"""Allocate candidate/interview/job ids (thin controller).

Generalizes `app.api.routes.employee_codes`'s pattern to every other resource
whose id is the primary key of its own table — see
`app.services.resource_codes`.

Mounted before the generic `/api/{resource}` router in `main.py`, so this
exact path wins over the catch-all — the same ordering trick the other
specific routers rely on.

Requires a dashboard session: minting one of these ids is an HR action, not a
public one.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.dependencies import get_session, require_user
from app.core.logging import get_logger
from app.services.resource_codes import allocate_code

router = APIRouter(prefix="/api/resource-codes", tags=["resource-codes"], dependencies=[Depends(require_user)])

logger = get_logger("curcle.resource_codes")


@router.post("/allocate/{resource}")
def allocate(resource: str, session: Session = Depends(get_session)) -> dict[str, str]:
    # `allocate_code` itself raises ValidationError (422) for an unrecognized
    # resource — no need to duplicate that check here.
    code = allocate_code(session, resource)
    logger.info("Allocated %s code %s", resource, code)
    return {"code": code}
