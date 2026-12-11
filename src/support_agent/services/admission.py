"""Bound work admitted per application process without an unbounded wait queue."""

from contextlib import asynccontextmanager
from functools import lru_cache

from anyio import CapacityLimiter, WouldBlock
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool


class WorkBusy(Exception):
    pass


class RejectedBeforeProcessing(HTTPException):
    """The caller may retry because the business operation has not started."""


@lru_cache(maxsize=16)
def limiter(operation: str, capacity: int) -> CapacityLimiter:
    return CapacityLimiter(capacity)


@asynccontextmanager
async def admit(operation: str, capacity: int):
    slots = limiter(operation, capacity)
    try:
        slots.acquire_nowait()
    except WouldBlock as exc:
        raise WorkBusy(operation) from exc
    try:
        yield
    finally:
        slots.release()


async def run_file_work(operation: str, capacity: int, function, *args):
    try:
        async with admit(operation, capacity):
            return await run_in_threadpool(function, *args)
    except WorkBusy as exc:
        raise RejectedBeforeProcessing(
            429, "文件处理繁忙，请稍后重试。", headers={"Retry-After": "3"}
        ) from exc
