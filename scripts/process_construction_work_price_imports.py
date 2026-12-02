"""Run the background CON-030 work price import processors."""
import argparse
import asyncio
import math
from pathlib import Path
import signal
import sys
from uuid import UUID, uuid4


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def parse_tenant_id(value):
    try:
        return UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Expected a tenant UUID.") from None


def positive_seconds(value):
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Expected positive seconds.") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("Expected positive seconds.")
    return seconds


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Process queued Construction work price imports.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Handle at most one eligible job.")
    mode.add_argument("--check-config", action="store_true", help="Check local settings without opening connections.")
    parser.add_argument("--tenant-id", action="append", type=parse_tenant_id, default=[], help="Tenant scope. Repeat for multiple tenants.")
    parser.add_argument("--poll-seconds", type=positive_seconds, default=2.0)
    parser.add_argument("--lease-seconds", type=positive_seconds, default=180.0)
    parser.add_argument("--timeout-seconds", type=positive_seconds, default=120.0)
    options = parser.parse_args(argv)
    if not options.check_config and not options.tenant_id:
        parser.error("--tenant-id is required for processing.")
    if options.timeout_seconds >= options.lease_seconds:
        parser.error("--timeout-seconds must be shorter than --lease-seconds.")
    options.tenant_id = tuple(dict.fromkeys(options.tenant_id))
    return options


async def run_worker(*, options, stop, platform_session_factory, processors):
    from database.repositories.job_queue import JobLeaseLostError

    lease_owner = f"work-price-import:{uuid4()}"
    processed = 0
    while not stop.is_set():
        handled = False
        deferred = False
        for tenant_id in options.tenant_id:
            for process in processors:
                if stop.is_set():
                    return processed
                try:
                    job_id = await process(
                        tenant_id=tenant_id, platform_session_factory=platform_session_factory,
                        lease_owner=lease_owner, lease_seconds=options.lease_seconds,
                        timeout_seconds=options.timeout_seconds,
                    )
                except (TimeoutError, JobLeaseLostError):
                    if options.once:
                        raise
                    deferred = True
                    print("WORK_PRICE_IMPORT_JOB_DEFERRED: timeout or lease unavailable", file=sys.stderr)
                    continue
                if job_id is not None:
                    if not isinstance(job_id, UUID):
                        raise ValueError("The work price processor returned an invalid receipt.")
                    handled = True
                    processed += 1
                    if options.once:
                        return processed

        if options.once:
            return processed
        if (not handled or deferred) and not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=options.poll_seconds)
            except TimeoutError:
                pass
    return processed


async def serve(options):
    from database.session import async_session, engine
    from database.construction_session import get_construction_session_factory
    from services.construction.construction_work_price_import_apply_worker import process_work_price_apply_once
    from services.construction.construction_work_price_import_artifact_storage import build_work_price_import_artifact_storage
    from services.construction.construction_work_price_import_worker import process_work_price_preview_once
    from services.portfolio_storage import close_portfolio_storage_http_client

    construction_engine = None
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = []
    try:
        construction_engine = get_construction_session_factory().kw["bind"]
        if engine.dialect.name != "postgresql" or construction_engine.dialect.name != "postgresql":
            raise ValueError("The work price worker requires PostgreSQL.")
        async with async_session() as platform_session:
            build_work_price_import_artifact_storage(platform_session=platform_session)

        if options.check_config:
            print("WORK_PRICE_IMPORT_WORKER_CONFIG: READY")
            return

        for signum in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(signum, stop.set)
                signals.append(signum)
            except (NotImplementedError, RuntimeError):
                pass

        processed = await run_worker(
            options=options, stop=stop, platform_session_factory=async_session,
            processors=(process_work_price_preview_once, process_work_price_apply_once),
        )
        print(f"WORK_PRICE_IMPORT_WORKER_STOPPED: processed_jobs={processed}")
    finally:
        for signum in signals:
            loop.remove_signal_handler(signum)
        try:
            await close_portfolio_storage_http_client()
        finally:
            try:
                if construction_engine is not None:
                    await construction_engine.dispose()
            finally:
                await engine.dispose()


def main(argv=None):
    options = parse_args(argv)
    try:
        asyncio.run(serve(options))
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("STOP: Work price import worker failed. No private details logged.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
