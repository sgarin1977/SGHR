"""Explicit internal expiration entrypoint; import performs no database I/O."""
# CON_B011_ENTITLEMENT_EXPIRATION_RUNTIME_V1
import argparse
import asyncio
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def batch_limit(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("Batch limit must be an integer.") from None
    if not 1 <= number <= 100:
        raise argparse.ArgumentTypeError("Batch limit must be between 1 and 100.")
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Process one bounded Construction entitlement expiration batch.",
    )
    parser.add_argument("--limit", type=batch_limit, default=100)
    parser.add_argument(
        "--check-config", action="store_true",
        help="Validate grace settings only; no database connections or mutations.",
    )
    return parser.parse_args(argv)


async def serve(settings, *, limit):
    from database.session import async_session, engine
    from services.platform_entitlement_expiration_runtime import (
        process_entitlement_expiration_once,
    )

    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    installed = []
    try:
        if engine.dialect.name != "postgresql":
            raise ValueError("Expiration runtime requires PostgreSQL.")
        try:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
            installed.append(signal.SIGTERM)
        except (NotImplementedError, RuntimeError):
            pass

        results = await process_entitlement_expiration_once(
            session_factory=async_session,
            settings=settings,
            limit=limit,
        )
        print("ENTITLEMENT_EXPIRATION_BATCH: changed=" + str(len(results)))
    finally:
        for signum in installed:
            loop.remove_signal_handler(signum)
        await engine.dispose()


def main(argv=None):
    args = parse_args(argv)
    try:
        from api.settings import ApiSubscriptionSettings
        settings = ApiSubscriptionSettings.from_env()
    except Exception:
        print(
            "STOP: Invalid PLATFORM_SUBSCRIPTION_GRACE_PERIOD_SECONDS configuration.",
            file=sys.stderr,
        )
        return 2

    if args.check_config:
        print(
            "ENTITLEMENT_EXPIRATION_CONFIG: READY; "
            "grace_period_seconds=" + str(settings.grace_period_seconds)
            + "; no database connections or mutations attempted"
        )
        return 0

    try:
        asyncio.run(serve(settings, limit=args.limit))
        return 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 130
    except Exception:
        print(
            "STOP: Entitlement expiration failed. "
            "Review the internal Platform connection and worker configuration. "
            "No private exception details printed.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
