import logging
import sys

import pytest
from filelock import Timeout

from app.services.device_deletion import process_deleted_devices
from app.services.quotas import enforce_all_quotas
from app.services.space_usage import compute_all_space_usage
from app.utils import LOG_DATE_FORMAT, LOG_FORMAT, get_worker_logger, run_worker_step


def test_worker_logger_matches_request_logger_format():
    access_logger = logging.getLogger("radegast.access")
    worker_parent = logging.getLogger("radegast.worker")

    log_a = get_worker_logger("space_usage")
    log_b = get_worker_logger("quotas")

    assert log_a.name == "radegast.worker.space_usage"
    assert log_b.name == "radegast.worker.quotas"
    assert worker_parent.level == logging.INFO
    assert len(worker_parent.handlers) == 1

    handler = worker_parent.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    assert handler.stream is sys.stderr
    assert handler.formatter is not None
    assert handler.formatter._fmt == LOG_FORMAT
    assert handler.formatter.datefmt == LOG_DATE_FORMAT

    access_handler = access_logger.handlers[0]
    assert access_handler.formatter._fmt == handler.formatter._fmt
    assert access_handler.formatter.datefmt == handler.formatter.datefmt


@pytest.mark.asyncio
async def test_run_worker_step_logs_timeout_and_errors(caplog):
    worker_logger = get_worker_logger("test_step")

    async def raise_timeout():
        raise Timeout("locked")

    async def raise_boom():
        raise RuntimeError("boom")

    with caplog.at_level(logging.DEBUG, logger="radegast.worker"):
        await run_worker_step("TEST_JOB", worker_logger, raise_timeout)
        await run_worker_step("TEST_JOB", worker_logger, raise_boom)

    messages = [r.getMessage() for r in caplog.records]
    assert any("[TEST_JOB] Skipping run" in m for m in messages)
    assert any("[TEST_JOB] Worker error" in m for m in messages)


@pytest.mark.asyncio
async def test_background_jobs_emit_progress_logs(db_session, caplog):
    with caplog.at_level(logging.INFO, logger="radegast.worker"):
        await compute_all_space_usage(db_session)
        await enforce_all_quotas(db_session)
        await process_deleted_devices(db_session)

    messages = [r.getMessage() for r in caplog.records]
    assert any("[SPACE_USAGE] Starting space usage calculation" in m for m in messages)
    assert any("[SPACE_USAGE] Completed space usage calculation" in m for m in messages)
    assert any("[QUOTA_ENFORCEMENT] Starting quota enforcement check" in m for m in messages)
    assert any("[QUOTA_ENFORCEMENT] Completed quota enforcement" in m for m in messages)
    assert any("[DEVICE_DELETION] Checking for soft-deleted devices" in m for m in messages)
    assert any("[DEVICE_DELETION] Completed device deletion check" in m for m in messages)
