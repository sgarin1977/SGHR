"""Local CLI and scheduling checks for the CON-030 worker entrypoint."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from scripts.process_construction_work_price_imports import parse_args, run_worker


@pytest.mark.parametrize("args", [
    ["--once"],
    ["--check-config", "--once"],
    ["--check-config", "--poll-seconds", "nan"],
    ["--check-config", "--lease-seconds", "10", "--timeout-seconds", "10"],
    ["--tenant-id", "invalid"],
])
def test_reject_invalid_worker_arguments(args):
    with pytest.raises(SystemExit) as error:
        parse_args(args)
    assert error.value.code == 2


def test_check_config_can_run_without_tenants():
    options = parse_args(["--check-config"])
    assert options.check_config and options.tenant_id == ()


@pytest.mark.asyncio
async def test_once_handles_at_most_one_job_and_probes_both_types():
    tenant = uuid4()
    options = parse_args(["--once", "--tenant-id", str(tenant)])
    preview = AsyncMock(return_value=None)
    apply = AsyncMock(return_value=uuid4())
    platform = object()
    processed = await run_worker(
        options=options, stop=asyncio.Event(), platform_session_factory=platform, processors=(preview, apply),
    )
    assert processed == 1
    preview.assert_awaited_once()
    apply.assert_awaited_once()
    expected = apply.await_args.kwargs
    assert preview.await_args.kwargs == expected
    assert expected["tenant_id"] == tenant and expected["platform_session_factory"] is platform


@pytest.mark.asyncio
async def test_background_pass_serves_each_tenant_and_stops_between_jobs():
    first, second = uuid4(), uuid4()
    options = parse_args(["--tenant-id", str(first), "--tenant-id", str(second), "--tenant-id", str(first)])
    stop = asyncio.Event()
    observed = []

    async def preview(*, tenant_id, **kwargs):
        observed.append(("preview", tenant_id))
        return uuid4()

    async def apply(*, tenant_id, **kwargs):
        observed.append(("apply", tenant_id))
        if tenant_id == second:
            stop.set()
        return uuid4()

    assert await run_worker(
        options=options, stop=stop, platform_session_factory=object(), processors=(preview, apply),
    ) == 4
    assert observed == [("preview", first), ("apply", first), ("preview", second), ("apply", second)]


@pytest.mark.asyncio
async def test_continuous_worker_keeps_processing_after_timeout(capsys):
    tenant = uuid4()
    options = parse_args(["--tenant-id", str(tenant)])
    stop = asyncio.Event()
    preview = AsyncMock(side_effect=TimeoutError("private resource"))
    async def apply(**kwargs):
        stop.set()
        return uuid4()

    assert await run_worker(
        options=options, stop=stop, platform_session_factory=object(), processors=(preview, apply),
    ) == 1
    logged = capsys.readouterr().err
    assert "WORK_PRICE_IMPORT_JOB_DEFERRED" in logged and "private resource" not in logged
