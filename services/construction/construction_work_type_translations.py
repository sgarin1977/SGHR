'''Version-bound translation of published Construction work-type labels.'''
from asyncio import Semaphore, gather, timeout

from services.construction.construction_content_translation import (
    ContentFieldKind,
    ContentTranslationKey,
    ContentTranslationRecord,
    ContentTranslationSource,
    ContentTranslationStatus,
    ContentTranslationUnavailable,
    select_content_translation,
)
from services.construction.construction_master_work_type_labels import ukrainian_master_work_type_labels
from services.construction.construction_onboarding import ConstructionOnboardingOperationError


class ConstructionWorkTypeTranslations:
    def __init__(self, *, authorizer, cache, translator_factory, origin):
        if origin not in ("master", "organization") or cache.session is not authorizer.session:
            raise ValueError("Work-type translations require the shared Construction session.")
        self.authorizer = authorizer
        self.translation_repository = cache
        self.translator_factory = translator_factory
        self.origin = origin

    async def _recheck(self, actor, transaction):
        self.authorizer._same_transaction(transaction)
        await self.authorizer._authorize(actor)
        self.authorizer._same_transaction(transaction)

    def _translation_source(self, version, parameter):
        entity = "version" if parameter is None else "parameter"
        version_id = version.version_id if self.origin == "master" else version.id
        return ContentTranslationSource(
            entity_type=f"construction.{self.origin}_work_type_{entity}",
            entity_id=version_id if parameter is None else parameter.id,
            field_name="name" if parameter is None else "label",
            source_language=version.source_language,
            source_version=version.version,
            original_text=version.name if parameter is None else parameter.label,
            field_kind=ContentFieldKind.TEXT,
        )

    async def _cached_translation(self, actor, key, *, lock=False):
        options = {"for_update": True} if lock else {}
        row = await self.translation_repository.get_exact(tenant_id=actor.tenant_id, key=key, **options)
        if row is None:
            return None, None
        stored_key = ContentTranslationKey(**{name: row[name] for name in vars(key)})
        if row["tenant_id"] != actor.tenant_id or stored_key != key:
            raise ConstructionOnboardingOperationError("Work-type translation context differs.")
        record = ContentTranslationRecord(
            key=stored_key, translated_text=row["translated_text"],
            translation_status=ContentTranslationStatus(row["translation_status"]),
            translated_at=row["translated_at"], reviewed_by=row["reviewed_by"],
        )
        return row, record

    async def read_labels(self, actor, fields, transaction):
        language = actor.language_code
        labels, missing = {}, {}
        for identifier, version, parameter in fields:
            if language == version.source_language:
                continue
            source = self._translation_source(version, parameter)
            key = source.key_for(language)
            _, cached = await self._cached_translation(actor, key)
            selected = select_content_translation(
                source=source, target_language=language, records=() if cached is None else (cached,),
            )
            if selected is not None and selected.translation_status is ContentTranslationStatus.VERIFIED:
                labels[identifier] = selected.translated_text
                continue
            if language == "uk" and self.origin == "master":
                seed = ukrainian_master_work_type_labels(version, () if parameter is None else (parameter,))
                if seed is not None and (parameter is None or parameter.parameter_code in seed["parameters"]):
                    continue
            if selected is None:
                missing[identifier] = source, key, cached
            else:
                labels[identifier] = selected.translated_text

        await self._recheck(actor, transaction)
        if not missing or self.translator_factory is None:
            return labels
        prepared = await self._prepare_translations(language, missing)
        if not prepared:
            return labels
        await self._recheck(actor, transaction)
        await self.authorizer.serialization.lock_member(tenant_id=actor.tenant_id, user_id=actor.user_id)
        await self._recheck(actor, transaction)
        wrote = False
        for identifier in missing:
            pending = prepared.get(identifier)
            if pending is None:
                continue
            record, saved = await self._save_translation(actor, pending)
            labels[identifier] = record.translated_text
            wrote = wrote or saved
        await self._recheck(actor, transaction)
        if wrote:
            await self.authorizer.session.commit()
        return labels

    async def _prepare_translations(self, language, missing):
        try:
            translator = self.translator_factory()
        except (TypeError, ValueError, ContentTranslationUnavailable):
            return {}
        prepared = {}
        slots = Semaphore(4)

        async def prepare(identifier, source, key, cached):
            async with slots:
                try:
                    result = await translator.prepare(
                        source=source, target_language=language,
                        records=() if cached is None else (cached,),
                    )
                except ContentTranslationUnavailable:
                    return
            pending = result.pending
            if (
                not isinstance(pending, ContentTranslationRecord)
                or pending.key != key
                or pending.translation_status is not ContentTranslationStatus.AUTO_TRANSLATED
                or pending.reviewed_by is not None
            ):
                raise ConstructionOnboardingOperationError("Prepared catalog translation differs.")
            prepared[identifier] = pending

        try:
            async with timeout(8):
                results = await gather(
                    *(prepare(identifier, *field) for identifier, field in missing.items()),
                    return_exceptions=True,
                )
        except TimeoutError:
            return prepared
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return prepared

    async def _save_translation(self, actor, pending):
        key = pending.key
        row, record = await self._cached_translation(actor, key, lock=True)
        if record is not None and record.translation_status is not ContentTranslationStatus.STALE:
            return record, False
        cache = self.translation_repository
        if row is None:
            saved = await cache.insert_automatic(
                tenant_id=actor.tenant_id, record=pending, as_of=self.authorizer._now(),
            )
        else:
            saved = await cache.replace_stale_automatic(
                tenant_id=actor.tenant_id, record=pending,
                expected_row_version=row["row_version"], as_of=self.authorizer._now(),
            )
        observed, record = await self._cached_translation(actor, key, lock=True)
        if record is None or record.translation_status is ContentTranslationStatus.STALE:
            raise ConstructionOnboardingOperationError("Catalog translation cache changed.")
        if saved is not None and (saved != observed or record != pending):
            raise ConstructionOnboardingOperationError("Saved catalog translation differs.")
        return record, saved is not None

