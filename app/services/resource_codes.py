"""Server-side id allocation for resources whose id is their own primary key.

Candidate, interview and job ids used to be minted in the browser with
`randomId('CAN', 900, 100)` / `randomId('INT')` / `randomId('JOB', 9000, 1000)`
— a random draw with no uniqueness check. Two HR users (or the same tab
retried after a network blip) could mint the same id at the same time, and
the old generic `create()` silently overwrote whoever already held it. See
docs/INCIDENT_ID_COLLISION.md.

Same fix as `app.services.employee_codes` (that module is left as-is; this is
its generalization to every other resource that needs it), generalized to a
single allocator parameterized by table. Uniqueness comes from a Postgres
sequence per resource (see `_CODE_SEQUENCES` in `app.db.database`), not from
checking-before-insert, which races.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.errors import RepositoryError, ValidationError
from app.core.logging import get_logger

logger = get_logger("curcle.resource_codes")

_MAX_ATTEMPTS = 5

#: table -> (sequence name, id prefix). Each sequence is created and
#: fast-forwarded past existing ids at boot — see
#: `Database.ensure_code_sequences` in app.db.database.
_SEQUENCES: dict[str, tuple[str, str]] = {
    "candidates": ("candidate_code_seq", "CAN-"),
    "interviews": ("interview_code_seq", "INT-"),
    "jobs": ("job_code_seq", "JOB-"),
}


def allocate_code(session: Session, table: str) -> str:
    """Return a fresh, unused id for `table`. Never returns one already in use."""
    if table not in _SEQUENCES:
        raise ValidationError(f"'{table}' does not have a managed id sequence")
    seq_name, prefix = _SEQUENCES[table]
    for _ in range(_MAX_ATTEMPTS):
        number = session.execute(text(f"SELECT nextval('{seq_name}')")).scalar_one()
        code = f"{prefix}{number}"
        taken = session.execute(
            text(f'SELECT 1 FROM "{table}" WHERE id = :id LIMIT 1'), {"id": code}
        ).first()
        if taken is None:
            return code
        logger.warning("%s code %s was already taken; drawing another.", prefix, code)
    raise RepositoryError(
        f"Could not allocate a free id for '{table}' after several attempts. "
        f"The {seq_name} sequence is likely behind the existing data."
    )
