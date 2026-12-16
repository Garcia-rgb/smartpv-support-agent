import asyncio

import pytest
from fastapi import HTTPException

from support_agent.services.admission import WorkBusy, admit, run_file_work


async def test_separate_workloads_and_release_on_error():
    async def second_ocr():
        async with admit("test-ocr", 1):
            pytest.fail("Accepted work over capacity")

    async with admit("test-ocr", 1):
        with pytest.raises(WorkBusy):
            await asyncio.create_task(second_ocr())
        async with admit("test-point-table", 1):
            pass
    with pytest.raises(ValueError):
        async with admit("test-ocr", 1):
            raise ValueError("Operation failed")
    async with admit("test-ocr", 1):
        pass


async def test_file_admission_returns_retry_after():
    async with admit("test-upload", 1):
        with pytest.raises(HTTPException) as error:
            await asyncio.create_task(
                run_file_work("test-upload", 1, pytest.fail, "Ran rejected work")
            )
    assert error.value.status_code == 429
    assert error.value.headers == {"Retry-After": "3"}

