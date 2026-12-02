"""Authorized reads and atomic audited writes for CON-022."""
from asyncio import Semaphore, gather
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator

from services.api_identity import ApiIdentityAccessError, ApiIdentityService
from services.construction.construction_audit import ConstructionAuditChange, ConstructionAuditLogger
from services.construction.construction_content_translation import (
    ConstructionContentTranslator, ContentFieldKind, ContentTranslationRecord, ContentTranslationSource,
    ContentTranslationStatus, ContentTranslationUnavailable, select_content_translation,
)
from services.construction.construction_foundation import (
    ConstructionRowVersionConflictError, require_expected_row_version,
)
from services.construction.construction_grants import ConstructionAccessContextResolver
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError, require_construction_access,
)
from services.construction.construction_starter_template_definitions import PHASES
from services.construction.construction_units import require_construction_unit
from services.module_access import ModuleDisabledError, SuiteDisabledError

MAX_VERSION = 2**63 - 1
READ = "construction.pricing.read"
EDIT = "construction.pricing.edit"
MAX_PARALLEL_NAME_TRANSLATIONS = 4


class ConstructionWorkItemValidationError(ValueError):
    pass


class ConstructionWorkItemNotFoundError(LookupError):
    pass


class ConstructionWorkItemOperationError(RuntimeError):
    pass


class WorkItemTranslationContextChanged(ConstructionWorkItemOperationError):
    pass


class WorkItemDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str
    unit_code: str
    work_phase_code: str
    source_language: str = Field(max_length=10, pattern=r"^[a-z]{2,3}([-_][A-Za-z0-9]{2,6})?$")
    active: bool

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("An explicit work name is required.")
        return value

    @field_validator("unit_code")
    @classmethod
    def valid_unit(cls, value):
        return require_construction_unit(value).code.value

    @field_validator("work_phase_code")
    @classmethod
    def valid_phase(cls, value):
        if value not in PHASES:
            raise ValueError("An existing work phase is required.")
        return value


class WorkItemState(WorkItemDefinition):
    id: UUID
    tenant_id: UUID
    row_version: int = Field(ge=1, le=MAX_VERSION)
    created_by: UUID
    created_at: AwareDatetime
    updated_at: AwareDatetime


FIELDS = tuple(WorkItemDefinition.model_fields)


@dataclass(frozen=True)
class WorkItemChange:
    item: WorkItemState
    changed: bool


@dataclass(frozen=True)
class WorkItemNamePresentation:
    item: WorkItemState
    target_language: str
    display_name: str
    translation_status: ContentTranslationStatus | None


@dataclass(frozen=True)
class WorkItemPage:
    items: tuple[WorkItemState, ...]
    next_after_id: UUID | None
    translated_names: tuple[WorkItemNamePresentation, ...] | None = None


def _definition(fields):
    try:
        return WorkItemDefinition.model_validate(fields).model_dump()
    except ValidationError:
        raise ConstructionWorkItemValidationError("Work item fields are invalid.") from None


def _state(row, tenant_id, item_id):
    if row is None:
        raise ConstructionWorkItemNotFoundError("Work item is unavailable.")
    try:
        item = WorkItemState.model_validate(row)
    except ValidationError:
        raise ConstructionWorkItemOperationError("Stored work item is invalid.") from None
    if (item.tenant_id, item.id) != (tenant_id, item_id) or item.updated_at < item.created_at:
        raise ConstructionWorkItemOperationError("Stored work item context differs.")
    return item


class ConstructionOrganizationWorkItemService:
    def __init__(
        self, *, session, repository, access_repository, event_repository, serialization, now_provider=None,
        translation_repository=None, translator_factory=None, translation_authority=None,
    ):
        if (translator_factory is None) != (translation_authority is None):
            raise ValueError("Automatic translations require a Platform authority check.")
        dependencies = (repository, access_repository, event_repository, serialization)
        if translation_repository is not None:
            dependencies += (translation_repository,)
        if session is None or any(
            getattr(dependency, "session", None) is not session for dependency in dependencies
        ):
            raise ValueError("Work items require one Construction transaction session.")
        self.session = session
        self.repository = repository
        self.access = access_repository
        self.serialization = serialization
        self.translations = translation_repository
        self.translator_factory = translator_factory
        self.translation_authority = translation_authority
        self.audit = ConstructionAuditLogger(event_repository=event_repository)
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.resolver = ConstructionAccessContextResolver(repository=access_repository, now_provider=self._now)

    def _now(self):
        now = self.now_provider()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ConstructionWorkItemOperationError("Work item clock is invalid.")
        return now

    def _same_transaction(self, transaction):
        if (self.session.get_transaction() is not transaction
                or self.session.in_transaction() is not True
                or self.session.get_nested_transaction() is not None):
            raise ConstructionWorkItemOperationError("Work item transaction changed.")

    async def _authorize(self, actor, permission, transaction):
        self._same_transaction(transaction)
        self.session.expire_all()
        if await self.access.has_active_platform_membership(
            tenant_id=actor.tenant_id, user_id=actor.user_id,
        ) is not True:
            raise ConstructionPermissionDeniedError("Work item membership is unavailable.")
        context = await self.resolver.resolve(actor=actor)
        require_construction_access(actor=actor, access_context=context, permission_code=permission)
        self._same_transaction(transaction)

    @asynccontextmanager
    async def _operation(self, actor, permission):
        if (getattr(actor, "status", None) != "active"
                or not isinstance(getattr(actor, "tenant_id", None), UUID)
                or not isinstance(getattr(actor, "user_id", None), UUID)):
            raise ConstructionPermissionDeniedError("Work item identity is unavailable.")
        transaction = self.session.get_transaction()
        if transaction is None or any(bool(getattr(self.session, key, ())) for key in ("new", "dirty", "deleted")):
            raise ConstructionWorkItemOperationError("A clean active outer transaction is required.")
        self._same_transaction(transaction)
        try:
            with self.session.no_autoflush:
                if permission == EDIT:
                    await self.serialization.lock_member(tenant_id=actor.tenant_id, user_id=actor.user_id)
                await self._authorize(actor, permission, transaction)
                yield transaction
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise ConstructionWorkItemOperationError("Work item rollback failed.") from None
            if isinstance(error, (
                ConstructionWorkItemValidationError, ConstructionWorkItemNotFoundError,
                ConstructionWorkItemOperationError, ConstructionRowVersionConflictError,
                ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
                ContentTranslationUnavailable, ModuleDisabledError, SuiteDisabledError,
            )) or not isinstance(error, Exception):
                raise
            raise ConstructionWorkItemOperationError("Work item operation failed.") from None

    async def get_item(self, *, actor, item_id):
        if not isinstance(item_id, UUID):
            raise ConstructionWorkItemValidationError("A work item UUID is required.")
        async with self._operation(actor, READ) as transaction:
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=item_id)
            await self._authorize(actor, READ, transaction)
            return _state(row, actor.tenant_id, item_id)

    async def get_localized_item(self, *, actor, item_id):
        if not isinstance(item_id, UUID):
            raise ConstructionWorkItemValidationError("A work item UUID is required.")
        async with self._operation(actor, READ) as transaction:
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=item_id)
            item = _state(row, actor.tenant_id, item_id)
            await self._authorize(actor, READ, transaction)
            language = actor.language_code
            source = self._name_source(item)
            key = source.key_for(language)
            if language == item.source_language:
                return WorkItemNamePresentation(item, language, item.name, None)
            if self.translations is None:
                raise ConstructionWorkItemOperationError("Work item translation cache is unavailable.")

            _, record = await self._cached_name(item.tenant_id, key)
            await self._check_name_source(actor, item, transaction)
            chosen = select_content_translation(
                source=source, target_language=language, records=() if record is None else (record,),
            )
            if chosen is None and self.translator_factory is not None:
                chosen = await self._translate_name(actor, item, source, key, record, transaction)
            if chosen is None:
                return WorkItemNamePresentation(item, language, item.name, None)
            return WorkItemNamePresentation(item, language, chosen.translated_text, chosen.translation_status)

    @staticmethod
    def _name_source(item):
        return ContentTranslationSource(
            entity_type="construction.organization_work_item", entity_id=item.id,
            field_name="name", source_language=item.source_language, source_version=item.row_version,
            original_text=item.name, field_kind=ContentFieldKind.TEXT,
        )

    async def _check_name_source(self, actor, item, transaction, *, lock=False):
        current = await self.repository.get_item(
            tenant_id=actor.tenant_id, item_id=item.id, for_update=lock,
        )
        await self._authorize(actor, READ, transaction)
        if _state(current, actor.tenant_id, item.id) != item:
            raise ConstructionRowVersionConflictError()

    async def _cached_name(self, tenant_id, key, *, lock=False):
        kwargs = {"for_update": True} if lock else {}
        saved = await self.translations.get_exact(tenant_id=tenant_id, key=key, **kwargs)
        if saved is None:
            return None, None
        if (not isinstance(saved, Mapping) or saved.get("tenant_id") != tenant_id
                or any(saved.get(name) != value for name, value in asdict(key).items())):
            raise ConstructionWorkItemOperationError("Cached work item translation context differs.")
        return saved, ContentTranslationRecord(
            key=key, translated_text=saved["translated_text"],
            translation_status=ContentTranslationStatus(saved["translation_status"]),
            translated_at=saved["translated_at"], reviewed_by=saved["reviewed_by"],
        )

    def _name_translator(self):
        try:
            return self.translator_factory()
        except (TypeError, ValueError):
            raise ContentTranslationUnavailable("Work item translation provider is unavailable.") from None

    @staticmethod
    async def _prepare_name(translator, source, key, cached):
        prepared = await translator.prepare(
            source=source, target_language=key.target_language, records=() if cached is None else (cached,),
        )
        pending = prepared.pending
        if (not isinstance(pending, ContentTranslationRecord) or pending.key != key
                or pending.translation_status is not ContentTranslationStatus.AUTO_TRANSLATED
                or pending.reviewed_by is not None):
            raise ConstructionWorkItemOperationError("Prepared work item translation differs.")
        return pending

    async def _translate_name(self, actor, item, source, key, cached, transaction):
        await self.translation_authority(actor, key)
        await self._authorize(actor, READ, transaction)
        pending = await self._prepare_name(self._name_translator(), source, key, cached)
        self._same_transaction(transaction)
        await self.serialization.lock_member(tenant_id=actor.tenant_id, user_id=actor.user_id)
        await self.translation_authority(actor, key)
        await self._check_name_source(actor, item, transaction, lock=True)
        record, wrote = await self._save_name(item, key, pending, transaction)
        await self.translation_authority(actor, key)
        await self._authorize(actor, READ, transaction)
        if wrote:
            await self.session.commit()
        return record

    async def _save_name(self, item, key, pending, transaction):
        row, record = await self._cached_name(item.tenant_id, key, lock=True)
        self._same_transaction(transaction)
        if record is not None and record.translation_status is not ContentTranslationStatus.STALE:
            return record, False

        if row is None:
            saved = await self.translations.insert_automatic(
                tenant_id=item.tenant_id, record=pending, as_of=self._now(),
            )
        else:
            saved = await self.translations.replace_stale_automatic(
                tenant_id=item.tenant_id, record=pending,
                expected_row_version=row["row_version"], as_of=self._now(),
            )
        self._same_transaction(transaction)
        observed, record = await self._cached_name(item.tenant_id, key, lock=True)
        if record is None or record.translation_status is ContentTranslationStatus.STALE:
            raise WorkItemTranslationContextChanged("Work item translation cache changed.")
        if saved is not None and (saved != observed or record != pending):
            raise ConstructionWorkItemOperationError("Saved work item translation differs.")
        return record, saved is not None

    async def _items_page(self, actor, limit, after_id, transaction, *, lock=False):
        options = {"for_update": True} if lock else {}
        rows = await self.repository.list_items(
            tenant_id=actor.tenant_id, limit=limit + 1, after_id=after_id, **options,
        )
        await self._authorize(actor, READ, transaction)
        items = tuple(_state(row, actor.tenant_id, row["id"]) for row in rows)
        ids = tuple(item.id for item in items)
        if len(ids) > limit + 1 or ids != tuple(sorted(set(ids))) or (
            after_id is not None and ids and ids[0] <= after_id
        ):
            raise ConstructionWorkItemOperationError("Stored work item page is invalid.")
        return WorkItemPage(items[:limit], ids[limit - 1] if len(ids) > limit else None)

    async def list_items(self, *, actor, limit=50, after_id=None, include_translations=False):
        if (type(limit) is not int or not 1 <= limit <= 100
                or after_id is not None and not isinstance(after_id, UUID)
                or type(include_translations) is not bool):
            raise ConstructionWorkItemValidationError("Work item page is invalid.")
        async with self._operation(actor, READ) as transaction:
            page = await self._items_page(actor, limit, after_id, transaction)
            if not include_translations:
                return page

            async def check_page(*, lock=False):
                current = await self._items_page(actor, limit, after_id, transaction, lock=lock)
                if current != page:
                    raise WorkItemTranslationContextChanged("Work item page changed.")

            names = await self._localized_page_names(actor, page.items, check_page, transaction)
            return WorkItemPage(page.items, page.next_after_id, names)

    async def _localized_page_names(self, actor, items, check_page, transaction):
        language = actor.language_code
        chosen = {}
        missing = []
        for item in items:
            source = self._name_source(item)
            key = source.key_for(language)
            if source.source_language == language:
                chosen[item.id] = None
                continue
            if self.translations is None:
                raise ConstructionWorkItemOperationError("Work item translation cache is unavailable.")
            _, record = await self._cached_name(item.tenant_id, key)
            usable = select_content_translation(
                source=source, target_language=language, records=() if record is None else (record,),
            )
            chosen[item.id] = usable
            if usable is None and self.translator_factory is not None:
                missing.append((item, source, key, record))

        await check_page()
        if missing:
            chosen.update(await self._translate_page_misses(actor, missing, check_page, transaction))
        names = []
        for item in items:
            record = chosen[item.id]
            names.append(WorkItemNamePresentation(
                item, language, record.translated_text if record else item.name,
                record.translation_status if record else None,
            ))
        return tuple(names)

    async def _translate_page_misses(self, actor, entries, check_page, transaction):
        keys_by_language = {key.source_language: key for _, _, key, _ in entries}
        for key in keys_by_language.values():
            await self.translation_authority(actor, key)
        await check_page()
        translator = self._name_translator()
        slots = Semaphore(MAX_PARALLEL_NAME_TRANSLATIONS)

        async def prepare(source, key, cached):
            async with slots:
                return await self._prepare_name(translator, source, key, cached)

        pending = await gather(
            *(prepare(source, key, cached) for _, source, key, cached in entries),
            return_exceptions=True,
        )
        for result in pending:
            if isinstance(result, BaseException):
                raise result
        self._same_transaction(transaction)

        await self.serialization.lock_member(tenant_id=actor.tenant_id, user_id=actor.user_id)
        for key in keys_by_language.values():
            await self.translation_authority(actor, key)
        await check_page(lock=True)
        chosen = {}
        wrote = False
        for (item, _, key, _), record in zip(entries, pending, strict=True):
            chosen[item.id], saved = await self._save_name(item, key, record, transaction)
            wrote = wrote or saved
        for key in keys_by_language.values():
            await self.translation_authority(actor, key)
        await check_page()
        if wrote:
            await self.session.commit()
        return chosen

    async def create_item(self, *, actor, fields, trace_id=None, manage_transaction=True):
        if type(manage_transaction) is not bool:
            raise ConstructionWorkItemValidationError("Work item transaction mode is invalid.")
        values = _definition(fields)
        async with self._operation(actor, EDIT) as transaction:
            item_id = uuid4()
            row = await self.repository.create_item(
                tenant_id=actor.tenant_id, item_id=item_id, created_by=actor.user_id, fields=values,
            )
            current = _state(row, actor.tenant_id, item_id)
            if (current.row_version != 1 or current.created_by != actor.user_id
                    or current.model_dump(include=set(FIELDS)) != values):
                raise ConstructionWorkItemOperationError("Created work item differs.")
            await self._audit(actor, current, before=None, fields=values, trace_id=trace_id, transaction=transaction)
            if manage_transaction:
                await self.session.commit()
            return WorkItemChange(current, True)

    async def update_item(self, *, actor, item_id, expected_row_version, fields,
                          trace_id=None, manage_transaction=True):
        if (not isinstance(item_id, UUID) or type(manage_transaction) is not bool
                or type(expected_row_version) is not int or not 1 <= expected_row_version <= MAX_VERSION
                or not isinstance(fields, Mapping) or not set(fields).issubset(FIELDS)):
            raise ConstructionWorkItemValidationError("Work item update is invalid.")
        async with self._operation(actor, EDIT) as transaction:
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=item_id, for_update=True)
            await self._authorize(actor, EDIT, transaction)
            before = _state(row, actor.tenant_id, item_id)
            require_expected_row_version(actual_row_version=before.row_version, expected_row_version=expected_row_version)
            original = before.model_dump(include=set(FIELDS))
            values = _definition({**original, **fields})
            changes = {key: values[key] for key in FIELDS if values[key] != original[key]}
            if not changes:
                if manage_transaction:
                    await self.session.commit()
                return WorkItemChange(before, False)
            if before.row_version == MAX_VERSION:
                raise ConstructionWorkItemValidationError("Work item version is exhausted.")
            row = await self.repository.update_item(
                tenant_id=actor.tenant_id, item_id=item_id, expected_row_version=expected_row_version,
                fields=changes, as_of=max(self._now(), before.updated_at),
            )
            if row is None:
                raise ConstructionRowVersionConflictError()
            current = _state(row, actor.tenant_id, item_id)
            if (current.row_version != before.row_version + 1 or current.created_by != before.created_by
                    or current.created_at != before.created_at or current.updated_at < before.updated_at
                    or current.model_dump(include=set(FIELDS)) != values):
                raise ConstructionWorkItemOperationError("Updated work item differs.")
            await self._audit(actor, current, before=before, fields=changes, trace_id=trace_id, transaction=transaction)
            if manage_transaction:
                await self.session.commit()
            return WorkItemChange(current, True)

    async def _audit(self, actor, current, *, before, fields, trace_id, transaction):
        self._same_transaction(transaction)
        await self.audit.record_operation(
            actor=actor, entity_type="construction_work_item", entity_id=current.id,
            event_type="construction_work_item_created" if before is None else "construction_work_item_updated",
            operation="create" if before is None else "update", trace_id=trace_id,
            changes=tuple(
                ConstructionAuditChange(key, None if before is None else getattr(before, key), fields[key])
                for key in FIELDS if key in fields
            ),
            details={"row_version": current.row_version,
                     "previous_row_version": None if before is None else before.row_version},
        )
        await self._authorize(actor, EDIT, transaction)


def build_construction_organization_work_item_service(*, session, platform_session=None, now_provider=None):
    from database.repositories.construction import ConstructionAccessRepository
    from database.repositories.construction.construction_content_translations import (
        ConstructionContentTranslationRepository,
    )
    from database.repositories.construction.construction_organization_work_items import (
        ConstructionOrganizationWorkItemRepository,
    )
    from database.repositories.event import EventRepository
    from database.repositories.platform_membership_serialization import PlatformMembershipSerializationRepository

    translator_factory, authority = None, None
    if platform_session is not None:
        from database.repositories.platform_catalog_translations import PlatformCatalogTranslationRepository
        from services.module_access import build_tenant_module_access_service, build_tenant_suite_access_service
        from services.translation import LibreTranslateProvider

        identity = ApiIdentityService(platform_session)
        languages = PlatformCatalogTranslationRepository(platform_session)
        suite = build_tenant_suite_access_service(platform_session)
        module = build_tenant_module_access_service(platform_session)

        async def authority(actor, key):
            if any(bool(getattr(platform_session, name, ())) for name in ("new", "dirty", "deleted")):
                raise ConstructionWorkItemOperationError("Platform translation session is not clean.")
            platform_session.expire_all()
            try:
                current = await identity.require_actor(user_id=actor.user_id, tenant_id=actor.tenant_id)
            except ApiIdentityAccessError:
                raise ConstructionPermissionDeniedError("Work item translation identity is unavailable.") from None
            if (current.user_id, current.tenant_id, current.status) != (actor.user_id, actor.tenant_id, "active"):
                raise ConstructionPermissionDeniedError("Work item translation identity differs.")
            if current.language_code != key.target_language:
                raise WorkItemTranslationContextChanged("Profile language changed.")
            for language in (key.source_language, key.target_language):
                if await languages.is_active_language(language) is not True:
                    raise ContentTranslationUnavailable("Work item translation language is unavailable.")
            await suite.require_enabled(tenant_id=actor.tenant_id, suite_code="construction")
            await module.require_enabled(tenant_id=actor.tenant_id, module_code="construction.core")

        def translator_factory():
            return ConstructionContentTranslator(provider=LibreTranslateProvider(), now_provider=now_provider)

    return ConstructionOrganizationWorkItemService(
        session=session, repository=ConstructionOrganizationWorkItemRepository(session),
        access_repository=ConstructionAccessRepository(session), event_repository=EventRepository(session),
        serialization=PlatformMembershipSerializationRepository(session), now_provider=now_provider,
        translation_repository=ConstructionContentTranslationRepository(session),
        translator_factory=translator_factory, translation_authority=authority,
    )
