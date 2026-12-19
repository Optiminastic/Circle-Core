"""create/replace/patch must never silently overwrite another record's data.

Regression coverage for the id-collision incident: the generic create() path
used to `upsert` (INSERT ... ON CONFLICT DO UPDATE), so a reused client-chosen
id silently replaced whoever already held it. See docs/INCIDENT_ID_COLLISION.md.
"""

from __future__ import annotations

import pytest

from app.core.errors import NotFoundError
from app.domain.registry import ResourceDef
from app.services.resource_service import ResourceService
from tests.fakes import InMemoryDocumentRepository

CANDIDATES = ResourceDef("candidates", "candidates", "id")


def test_create_generates_an_id_when_none_supplied():
    service = ResourceService(InMemoryDocumentRepository())
    created = service.create(CANDIDATES, {"fullName": "Jane"})
    assert created["id"]


def test_create_with_a_reused_id_conflicts_instead_of_overwriting():
    repo = InMemoryDocumentRepository()
    service = ResourceService(repo)
    service.create(CANDIDATES, {"id": "CAN-1", "fullName": "Original Person"})

    with pytest.raises(Exception) as excinfo:
        service.create(CANDIDATES, {"id": "CAN-1", "fullName": "Impostor"})
    assert getattr(excinfo.value, "status_code", None) == 409

    # The original record must be untouched.
    assert repo.get("candidates", "CAN-1")["fullName"] == "Original Person"


def test_replace_on_a_missing_id_404s_instead_of_creating():
    service = ResourceService(InMemoryDocumentRepository())
    with pytest.raises(NotFoundError):
        service.replace(CANDIDATES, "CAN-999", {"fullName": "Ghost"})


def test_replace_on_an_existing_id_updates_it():
    repo = InMemoryDocumentRepository()
    service = ResourceService(repo)
    service.create(CANDIDATES, {"id": "CAN-2", "fullName": "Old Name"})
    updated = service.replace(CANDIDATES, "CAN-2", {"fullName": "New Name"})
    assert updated["fullName"] == "New Name"
    assert repo.get("candidates", "CAN-2")["fullName"] == "New Name"


def test_patch_on_a_missing_id_404s_instead_of_creating():
    service = ResourceService(InMemoryDocumentRepository())
    with pytest.raises(NotFoundError):
        service.patch(CANDIDATES, "CAN-999", {"fullName": "Ghost"})
