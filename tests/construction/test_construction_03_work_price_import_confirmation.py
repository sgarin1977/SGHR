"""CON-030 confirmation against the exact private preview with local transactions."""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select

from services.construction.construction_permissions import ConstructionPermissionDeniedError
from services.construction.construction_work_price_import import WorkPriceImportRow
from services.construction.construction_work_price_import_artifact import (
    WorkPricePreviewArtifactError, WorkPricePreviewBinding, encode_work_price_preview,
)
from services.construction.construction_work_price_import_artifact_storage import ConstructionWorkPriceImportArtifactStorage
from services.construction.construction_work_price_import_confirmation import ConstructionWorkPriceImportConfirmation
from services.construction.construction_work_price_import_queue import RESOURCE_TYPE
from services.construction.construction_work_price_import_service import (
    ConstructionWorkPriceImportService, WorkPriceImportConflictError,
)
from services.construction.construction_work_price_import_source import PREVIEW_FILE_ENTITY_TYPE, work_price_import_source_prefix
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books
from test_construction_03_work_price_import_queue import import_queue, ready_file, submit
from test_construction_03_work_prices import audits, create, create_book, work_prices


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["applied", "unready", "tampered", "stale", "revoked", "finalize_failure"])
async def test_confirm_stored_preview_is_atomic(import_queue, monkeypatch, scenario):
    c = import_queue
    c.imports.c.applied_at.type = LocalUTC()
    repository = c.import_queue.repository
    monkeypatch.setattr(repository, "table", c.imports)
    book = await create_book(c)
    ready_file(c, book)
    queued = await submit(c, book)

    imports = ConstructionWorkPriceImportService(prices=c.price_service)
    amount = Decimal("17.22000001")
    begin(c)
    shown = await imports.preview_rows(
        actor=c.actor, book_id=book.id, rows=(WorkPriceImportRow(2, c.item, "M2", amount),),
    )
    c.sync.rollback()
    binding = WorkPricePreviewBinding(
        job_id=queued.job_id, import_id=queued.import_id, tenant_id=c.tenant, user_id=c.user,
        book_id=book.id, source_file_id=c.source_file_id, sheet_name="Prices",
    )
    artifact = encode_work_price_preview(binding=binding, preview=shown)
    digest = artifact.sha256_hex
    file_id = uuid4()
    prefix = work_price_import_source_prefix(tenant_id=c.tenant, book_id=book.id)
    file = SimpleNamespace(
        id=file_id, tenant_id=c.tenant, owner_user_id=c.user, entity_type=PREVIEW_FILE_ENTITY_TYPE,
        entity_id=queued.import_id, file_type="json", mime_type="application/json",
        storage_provider="supabase", storage_path=f"{prefix}previews/{queued.import_id}/{digest}.json",
        status="ready", visibility_scope="private", public_url=None, antivirus_status="clean",
        size_bytes=len(artifact.content), provider_metadata={"sha256": digest},
    )
    c.sync.execute(insert(c.imports.metadata.tables["file_storage_objects"]), {"id": file_id})
    if scenario != "unready":
        c.sync.execute(c.imports.update().where(c.imports.c.id == queued.import_id).values(
            preview_file_id=file_id, preview_sha256=digest, row_version=2,
        ))
        c.sync.execute(c.jobs.update().where(c.jobs.c.id == queued.job_id).values(
            status="READY", progress=100, result_reference=f"{RESOURCE_TYPE}:{queued.import_id}",
        ))
    c.sync.commit()

    async def download(**kwargs):
        if scenario == "revoked":
            c.membership = False
        if scenario == "tampered":
            return artifact.content[:-1] + b" "
        return artifact.content

    provider = SimpleNamespace(download_private=AsyncMock(side_effect=download))
    platform_files = SimpleNamespace(session=object(), get_downloadable_file=AsyncMock(return_value=file))
    storage = ConstructionWorkPriceImportArtifactStorage(
        files=platform_files, storage=provider, storage_provider_name="supabase",
    )
    confirmation = ConstructionWorkPriceImportConfirmation(imports=imports, repository=repository, storage=storage)
    if scenario == "stale":
        await create(c, book, Decimal("99"))
    if scenario == "finalize_failure":
        async def reject_finalize(**kwargs):
            current = c.sync.execute(select(c.prices.c.base_sell_price)).scalar_one()
            assert current == amount
            assert len(audits(c)) == 1
            return None
        monkeypatch.setattr(repository, "mark_applied", reject_finalize)

    commits = c.session.commits
    begin(c)
    if scenario == "applied":
        result = await confirmation.confirm(actor=c.actor, import_id=queued.import_id, trace_id="import-confirm")
        assert result.import_id == queued.import_id and result.applied_at == c.now
        assert c.session.commits == commits + 1
        begin(c)
        assert await confirmation.confirm(actor=c.actor, import_id=queued.import_id) == result
        info = c.sync.execute(select(c.imports)).mappings().one()
        assert (info["applied_at"], info["row_version"]) == (result.applied_at, 3)
        assert c.sync.execute(select(c.prices.c.base_sell_price)).scalar_one() == amount
        assert len(audits(c)) == 1 and audits(c)[0]["trace_id"] == "import-confirm"
        provider.download_private.assert_awaited_once_with(storage_path=file.storage_path, max_bytes=file.size_bytes)
        return

    expected = {
        "unready": WorkPriceImportConflictError,
        "tampered": WorkPricePreviewArtifactError,
        "stale": WorkPriceImportConflictError,
        "revoked": ConstructionPermissionDeniedError,
        "finalize_failure": WorkPriceImportConflictError,
    }[scenario]
    with pytest.raises(expected):
        await confirmation.confirm(actor=c.actor, import_id=queued.import_id, trace_id="import-confirm")
    assert c.session.commits == commits
    info = c.sync.execute(select(c.imports)).mappings().one()
    assert (info["applied_at"], info["row_version"]) == (None, 1 if scenario == "unready" else 2)
    assert c.sync.execute(select(c.prices.c.base_sell_price)).scalars().all() == (
        [Decimal("99")] if scenario == "stale" else []
    )
    assert len(audits(c)) == (1 if scenario == "stale" else 0)
    if scenario == "unready":
        provider.download_private.assert_not_awaited()
