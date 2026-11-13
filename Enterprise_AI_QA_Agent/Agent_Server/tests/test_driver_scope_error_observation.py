"""A real startup read error must not leave SDK callback futures unobserved."""
import asyncio
import gc
import sys

import pytest

pytestmark=pytest.mark.skipif(sys.platform!="win32",reason="requires actual native driver")


@pytest.mark.asyncio
async def test_startup_read_failure_observes_all_original_sdk_callbacks(monkeypatch):
    from src.runtime.playwright_driver_process import _PipeReader,start_owned_playwright
    loop=asyncio.get_running_loop()
    previous=loop.get_exception_handler()
    errors=[]
    loop.set_exception_handler(lambda _,context:errors.append(context.get("message")))
    async def fail(self,size): raise OSError("controlled startup callback read failure")
    monkeypatch.setattr(_PipeReader,"readexactly",fail)
    try:
        with pytest.raises(OSError,match="startup callback read failure"):
            await asyncio.wait_for(start_owned_playwright(close_timeout=10),5)
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0)
        assert not errors,errors
    finally:
        loop.set_exception_handler(previous)
