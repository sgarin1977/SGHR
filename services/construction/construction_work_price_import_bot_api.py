"""Telegram client for existing CON-030 file and preview endpoints."""
import json
import re
from urllib.parse import unquote, urlsplit
from uuid import UUID

from api.routes.construction_work_price_imports import (
    WorkPriceImportConfirmationRequest, WorkPriceImportEnvelope,
    WorkPriceImportJobEnvelope, WorkPriceImportRequest,
)
from api.schemas import FileCompleteResponse, FileDownloadResponse, FileUploadRequestResponse
from services.construction.construction_company_logo_api import (
    SignedLogoTransfer, origin_parts, signed_url,
)
from services.construction.construction_jobs import ConstructionJobStatus
from services.construction.construction_language_bot_api import ConstructionLanguageBotApi, problem
from services.construction.construction_work_price_import_source import (
    SOURCE_FILE_ENTITY_TYPE, XLSX_MIME_TYPE, work_price_import_source_prefix,
)
from services.construction.construction_work_price_import_artifact import (
    WorkPricePreviewArtifactError, WorkPricePreviewBinding, decode_work_price_preview,
)
from services.construction.construction_work_price_import_artifact_storage import (
    MAX_PREVIEW_BYTES, PREVIEW_MIME_TYPE,
)
from services.files import DOCUMENT_MAX_SIZE_BYTES


def checked_response(schema, result):
    if result.meta != {}:
        raise problem()
    try:
        return schema.model_validate_json(json.dumps({
            "data": result.data, "meta": result.meta, "request_id": result.request_id,
        }, allow_nan=False)).data
    except (TypeError, ValueError):
        raise problem() from None


class WorkPriceImportBotApi(ConstructionLanguageBotApi):
    def __init__(self, entry, *, transfer=None):
        super().__init__(entry)
        self.transfer = SignedLogoTransfer() if transfer is None else transfer

    async def _access(self, *, telegram_user_id, tenant_id, expected_user_id, edit):
        if not isinstance(expected_user_id, UUID):
            raise problem(403, "account_unavailable")
        session, home = await self._session(
            telegram_user_id=telegram_user_id, tenant_id=tenant_id,
            expected_user_id=expected_user_id,
        )
        if edit and home.get("can_edit_pricing_profiles") is not True:
            raise problem(403, "permission_required")
        return session

    async def upload_source(self, *, book_id, filename, content, **binding):
        if (
            not isinstance(book_id, UUID) or not book_id.int
            or not isinstance(filename, str) or not 1 <= len(filename) <= 255
            or filename != filename.strip() or not filename.lower().endswith(".xlsx")
            or "/" in filename or "\\" in filename or not filename.isprintable()
            or not isinstance(content, bytes) or not 0 < len(content) <= DOCUMENT_MAX_SIZE_BYTES
            or not content.startswith(b"PK\x03\x04")
        ):
            raise problem(422, "invalid_work_price_workbook")

        session = await self._access(edit=True, **binding)
        api = self.entry.api.construction
        origin = await self._storage_origin(session)

        reserved = await api._request(
            "POST", "files/upload-request", session=session, json_body={
                "object_type": SOURCE_FILE_ENTITY_TYPE, "entity_id": str(book_id),
                "filename": filename, "mime_type": XLSX_MIME_TYPE, "size_bytes": len(content),
            },
        )
        file = checked_response(FileUploadRequestResponse, reserved)
        if (
            not file.id.int or file.status != "pending_upload" or file.mime_type != XLSX_MIME_TYPE
            or type(reserved.data["size_bytes"]) is not int or file.size_bytes != len(content)
            or type(reserved.data["expires_in"]) is not int or file.expires_in <= 0
        ):
            raise problem()

        await self.transfer.put(
            url=signed_url(file.upload_url, origin, upload=True),
            origin=origin, mime=XLSX_MIME_TYPE, content=content,
        )
        completed = await api._request("POST", f"files/{file.id}/complete", session=session)
        ready = checked_response(FileCompleteResponse, completed)
        if (
            ready.id != file.id or ready.status != "ready"
            or ready.antivirus_status not in ("not_scanned", "clean")
            or ready.mime_type != XLSX_MIME_TYPE
            or type(completed.data["size_bytes"]) is not int or ready.size_bytes != len(content)
            or ready.completed_at.utcoffset() is None
        ):
            raise problem()
        return ready.id

    async def submit_preview(self, *, book_id, source_file_id, sheet_name, key, **binding):
        if (
            not isinstance(book_id, UUID) or not book_id.int
            or not isinstance(source_file_id, UUID) or not source_file_id.int
            or not isinstance(sheet_name, str) or not 1 <= len(sheet_name) <= 31
            or not sheet_name.strip() or "\x00" in sheet_name
            or not isinstance(key, UUID) or not key.int
        ):
            raise problem(422, "invalid_work_price_import")
        session = await self._access(edit=True, **binding)
        body = WorkPriceImportRequest(
            price_book_id=book_id, source_file_id=source_file_id, sheet_name=sheet_name,
        )
        result = await self.entry.api.construction._request(
            "POST", "construction/imports", session=session,
            json_body=body.model_dump(mode="json"), idempotency_key=str(key),
        )
        queued = checked_response(WorkPriceImportEnvelope, result)
        if not queued.job_id.int or not queued.import_id.int:
            raise problem()
        return queued

    async def _job_status(self, *, job_id, import_id, **binding):
        if not isinstance(job_id, UUID) or not job_id.int or not isinstance(import_id, UUID) or not import_id.int:
            raise problem(422, "invalid_work_price_import")

        session = await self._access(edit=False, **binding)
        result = await self.entry.api.construction._request(
            "GET", f"construction/jobs/{job_id}", session=session,
        )
        job = checked_response(WorkPriceImportJobEnvelope, result)
        if job.job_id != job_id or job.import_id != import_id:
            raise problem()
        return job

    async def submit_confirmation(self, *, import_id, preview_job_id, key, **binding):
        if any(not isinstance(value, UUID) or not value.int for value in (import_id, preview_job_id, key)):
            raise problem(422, "invalid_work_price_import")

        session = await self._access(edit=True, **binding)
        body = WorkPriceImportConfirmationRequest(import_id=import_id, confirm=True)
        result = await self.entry.api.construction._request(
            "POST", "construction/imports", session=session,
            json_body=body.model_dump(mode="json"), idempotency_key=str(key),
        )
        queued = checked_response(WorkPriceImportEnvelope, result)
        if queued.import_id != import_id or not queued.job_id.int or queued.job_id == preview_job_id:
            raise problem()
        return queued

    async def apply_status(self, *, job_id, import_id, **binding):
        job = await self._job_status(job_id=job_id, import_id=import_id, **binding)
        if job.result_url is not None:
            raise problem()
        if job.status is ConstructionJobStatus.READY:
            if job.progress != 100 or job.applied_at is None or job.applied_at.utcoffset() is None or job.error_code is not None:
                raise problem()
        elif job.applied_at is not None:
            raise problem()
        return job

    async def preview_status(self, *, job_id, import_id, **binding):
        job = await self._job_status(job_id=job_id, import_id=import_id, **binding)
        if job.applied_at is not None:
            raise problem()
        preview_file_id = None
        if job.status is ConstructionJobStatus.READY:
            try:
                prefix, suffix = "/api/v1/files/", "/download-url"
                preview_file_id = UUID(job.result_url.removeprefix(prefix).removesuffix(suffix))
                if (
                    not preview_file_id.int or job.result_url != f"{prefix}{preview_file_id}{suffix}"
                    or job.progress != 100
                ):
                    raise ValueError("Invalid preview file.")
            except (AttributeError, ValueError):
                raise problem() from None
        elif job.result_url is not None:
            raise problem()
        return job, preview_file_id

    async def _storage_origin(self, session):
        api = self.entry.api.construction
        capabilities = await api.company_profile_capabilities(session=session)
        data = capabilities.data
        if not isinstance(data, dict) or data.get("tenant_id") != str(session.tenant_id):
            raise problem()
        origin = data.get("storage_origin")
        if origin is None:
            raise problem(503, "files_unavailable")
        try:
            origin_parts(origin)
        except (TypeError, ValueError):
            raise problem() from None
        return origin

    async def read_preview(
        self, *, file_id, job_id, import_id, book_id, source_file_id, sheet_name, **binding,
    ):
        if not isinstance(file_id, UUID) or not file_id.int:
            raise problem(422, "invalid_work_price_import")
        session = await self._access(edit=False, **binding)
        try:
            expected = WorkPricePreviewBinding(
                job_id=job_id, import_id=import_id, book_id=book_id,
                source_file_id=source_file_id, sheet_name=sheet_name,
                tenant_id=session.tenant_id, user_id=session.user_id,
            )
        except ValueError:
            raise problem(422, "invalid_work_price_import") from None

        origin = await self._storage_origin(session)
        result = await self.entry.api.construction._request(
            "GET", f"files/{file_id}/download-url", session=session,
        )
        file = checked_response(FileDownloadResponse, result)
        if (
            file.id != file_id or file.mime_type != PREVIEW_MIME_TYPE
            or type(result.data["size_bytes"]) is not int or not 1 <= file.size_bytes <= MAX_PREVIEW_BYTES
            or type(result.data["expires_in"]) is not int or file.expires_in <= 0
        ):
            raise problem()
        url = signed_url(file.download_url, origin, upload=False)
        path = unquote(urlsplit(url.get_secret_value()).path)
        storage_key = path.removeprefix("/storage/v1/object/sign/").partition("/")[2]
        prefix = work_price_import_source_prefix(tenant_id=session.tenant_id, book_id=book_id)
        directory = f"{prefix}previews/{import_id}/"
        match = re.fullmatch(re.escape(directory) + r"([0-9a-f]{64})\.json", storage_key)
        if match is None:
            raise problem(code="invalid_storage_url")

        content = await self.transfer.get(
            url=url, origin=origin, mime=PREVIEW_MIME_TYPE, size=file.size_bytes,
        )
        try:
            return decode_work_price_preview(
                content=content, expected_sha256=match[1], binding=expected,
            )
        except WorkPricePreviewArtifactError:
            raise problem() from None
