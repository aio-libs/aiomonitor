from __future__ import annotations

import asyncio
import os
import re
import time

import aiohttp
import pytest

from aiomonitor import Monitor


def make_monitor(unused_port, **kwargs) -> Monitor:
    return Monitor(
        asyncio.get_running_loop(),
        termui_port=unused_port(),
        webui_port=unused_port(),
        telemetry_port=unused_port(),
        console_enabled=False,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_prometheus_exporter(unused_port) -> None:
    with make_monitor(unused_port, telemetry_enabled=True) as mon:
        url = f"http://127.0.0.1:{mon._telemetry_port}/prometheus"
        async with aiohttp.ClientSession() as client:
            async with client.get(url) as resp:
                assert resp.status == 200
                assert resp.content_type == "text/plain"
                body = await resp.text()

    lines = body.splitlines()
    # The TYPE line must name the sample's metric for Prometheus to accept it.
    assert lines[0] == "# TYPE asyncio_running_tasks gauge"
    m = re.fullmatch(r'asyncio_running_tasks\{pid="(\d+)"\} (\d+) (\d+)', lines[1])
    assert m is not None
    assert int(m.group(1)) == os.getpid()
    assert int(m.group(2)) >= 1  # at least the test itself
    # Prometheus timestamps are in milliseconds.
    assert abs(int(m.group(3)) - time.time() * 1000) < 60_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs", [{}, {"telemetry_enabled": False}], ids=["default", "explicit"]
)
async def test_telemetry_disabled(unused_port, kwargs) -> None:
    with make_monitor(unused_port, **kwargs) as mon:
        url = f"http://127.0.0.1:{mon._telemetry_port}/prometheus"
        async with aiohttp.ClientSession() as client:
            with pytest.raises(aiohttp.ClientConnectorError):
                async with client.get(url):
                    pass
