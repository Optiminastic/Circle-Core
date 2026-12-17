"""Meta endpoints: root info and health (incl. DB connectivity)."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends

from app.api.dependencies import get_database
from app.db.database import Database

router = APIRouter(tags=["meta"])

# Baked in at image build time (see Dockerfile's GIT_SHA build-arg) so a deploy
# can verify the container it just health-checked is actually running the
# commit it just built, not a stale container left over from a prior deploy.
_GIT_SHA = os.environ.get("GIT_SHA", "unknown")


def _status(database: Database) -> dict[str, Any]:
    """Minimal liveness/DB response — no app internals (resource list) exposed."""
    db_ok = database.healthcheck()
    return {
        "status": "ok" if db_ok else "degraded",
        "database": "up" if db_ok else "down",
        "git_sha": _GIT_SHA,
    }


@router.get("/")
def root(database: Database = Depends(get_database)) -> dict[str, Any]:
    return _status(database)


@router.get("/api/health")
def health(database: Database = Depends(get_database)) -> dict[str, Any]:
    return _status(database)
