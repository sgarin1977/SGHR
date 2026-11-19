"""Local runtime transaction tests; no deployed or native acceptance claim."""
# CON_B011_ENTITLEMENT_EXPIRATION_RUNTIME_V1
import asyncio
import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session

from api.settings import ApiSubscriptionSettings
from database.repositories.event import EventRepository
from services.platform_entitlement_expiration import (
    PlatformEntitlementExpirationService,
)
from services.platform_entitlement_expiration_runtime import (
    process_entitlement_expiration_once,
)
from test_platform_subscription_admin import admin_case, AdminSession
from test_platform_manual_module_access import access_case, NOW
from test_platform_entitlement_expiration import (
    expiration_case, LocalExpirationRepository, seed, row, audits,
)


@pytest.fixture
def runtime_case(expiration_case):
    c = expiration_case
    c.commits = 0
    c.runtime_rollbacks = 0
    c.mode = "normal"
    c.factory_calls = 0
    c.received_grace = []

    class Adapter(AdminSession):
        def __init__(self):
            super().__init__(Session(c.sync.get_bind()))
            self.sync_session = self.sync
            self.add = self.sync.add

        async def flush(self):
            self.sync.flush()

        @asynccontextmanager
        async def begin(self):
            self.sync.begin()
            try:
                yield
                if c.mode == "commit":
                    raise RuntimeError("private commit failure")
                self.sync.commit()
                c.commits += 1
            except BaseException:
                self.sync.rollback()
                c.runtime_rollbacks += 1
                raise

    @asynccontextmanager
    async def factory():
        c.factory_calls += 1
        adapter = Adapter()
        try:
            yield adapter
        finally:
            adapter.sync.close()

    def worker_factory(*, session, grace_period_seconds):
        c.received_grace.append(grace_period_seconds)
        repository = LocalExpirationRepository(session)
        repository.table = c.entitlements
        repository.modules = c.access_repository.modules
        repository.suites = c.access_repository.suites
        repository.links = c.access_repository.suite_modules
        worker = PlatformEntitlementExpirationService(
            session=session, repository=repository,
            events=EventRepository(session),
            grace_period_seconds=grace_period_seconds,
            now_provider=lambda: NOW,
        )
        original = worker.run_batch

        async def run_batch(*, limit):
            result = await original(limit=limit)
            if c.mode == "cancel":
                raise asyncio.CancelledError()
            if c.mode == "timeout":
                await asyncio.Event().wait()
            if c.mode == "error":
                raise RuntimeError("private runtime failure")
            if c.mode == "result":
                return (object(),)
            return result

        worker.run_batch = run_batch
        return worker

    c.runtime_factory = factory
    c.worker_factory = worker_factory
    return c


async def process(c, *, grace=0, timeout=1, **options):
    # Avoid overlapping test-only SQLite transactions on its shared connection.
    c.sync.rollback()
    return await process_entitlement_expiration_once(
        session_factory=c.runtime_factory,
        settings=ApiSubscriptionSettings(grace_period_seconds=grace),
        service_factory=c.worker_factory,
        timeout_seconds=timeout,
        **options,
    )


@pytest.mark.asyncio
async def test_runtime_uses_shared_grace_and_commits_batch_once(runtime_case):
    c = runtime_case
    before = seed(c)
    result = await process(c, grace=60)
    assert len(result) == 1
    assert result[0].entitlement.status == "GRACE_PERIOD"
    assert c.received_grace == [60]
    assert c.commits == 1 and c.runtime_rollbacks == 0
    assert row(c, before["id"])["status"] == "GRACE_PERIOD"
    assert len(audits(c)) == 1

    assert await process(c, grace=60) == ()
    assert c.commits == 2
    assert len(audits(c)) == 1
    assert row(c, before["id"])["row_version"] == 2


@pytest.mark.asyncio
async def test_empty_batch_commits_without_creating_rights(runtime_case):
    c = runtime_case
    assert await process(c) == ()
    assert c.commits == 1
    assert audits(c) == []
    assert row(c, c.free_id) == c.initial


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, error", [
    ("error", RuntimeError),
    ("commit", RuntimeError),
    ("cancel", asyncio.CancelledError),
    ("timeout", TimeoutError),
    ("result", ValueError),
])
async def test_runtime_failures_rollback_status_and_real_audit(
    runtime_case, mode, error,
):
    c = runtime_case
    before = seed(c)
    c.mode = mode
    with pytest.raises(error):
        await process(c, timeout=0.02 if mode == "timeout" else 1)
    assert c.commits == 0
    assert c.runtime_rollbacks == 1
    assert row(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 101, True, 1.5])
async def test_invalid_limit_is_rejected_before_opening_session(runtime_case, limit):
    c = runtime_case
    with pytest.raises(ValueError):
        await process(c, limit=limit)
    assert c.factory_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, -1, True, float("inf"), float("nan")])
async def test_invalid_timeout_is_rejected_before_opening_session(runtime_case, timeout):
    c = runtime_case
    with pytest.raises(ValueError):
        await process(c, timeout=timeout)
    assert c.factory_calls == 0


def load_cli():
    path = (
        Path(__file__).resolve().parents[1]
        / "scripts/process_platform_entitlement_expiration.py"
    )
    spec = importlib.util.spec_from_file_location("expiration_cli_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_import_and_config_check_do_not_open_database(monkeypatch, capsys):
    import builtins

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "database.session":
            raise AssertionError("Configuration check attempted database import")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    cli = load_cli()
    cli.serve = AsyncMock()
    monkeypatch.setattr(
        ApiSubscriptionSettings, "from_env",
        staticmethod(lambda: ApiSubscriptionSettings(grace_period_seconds=60)),
    )
    assert cli.main(["--check-config"]) == 0
    assert "grace_period_seconds=60" in capsys.readouterr().out
    cli.serve.assert_not_awaited()


def test_cli_configuration_error_is_sanitized(monkeypatch, capsys):
    cli = load_cli()

    def invalid():
        raise ValueError("private configuration detail")

    monkeypatch.setattr(
        ApiSubscriptionSettings, "from_env", staticmethod(invalid),
    )
    cli.serve = AsyncMock()
    assert cli.main(["--check-config"]) == 2
    assert "private configuration detail" not in capsys.readouterr().err
    cli.serve.assert_not_awaited()


def test_cli_runtime_error_is_sanitized(monkeypatch, capsys):
    cli = load_cli()
    monkeypatch.setattr(
        ApiSubscriptionSettings, "from_env",
        staticmethod(lambda: ApiSubscriptionSettings()),
    )
    cli.serve = AsyncMock(side_effect=RuntimeError("private database detail"))
    assert cli.main([]) == 1
    assert "private database detail" not in capsys.readouterr().err
    cli.serve.assert_awaited_once()


@pytest.mark.parametrize("value", ["0", "101", "1.5"])
def test_cli_rejects_invalid_batch_size(value):
    cli = load_cli()
    with pytest.raises(SystemExit) as error:
        cli.parse_args(["--limit", value])
    assert error.value.code == 2
