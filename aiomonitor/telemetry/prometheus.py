from __future__ import annotations

import asyncio
import io
import os
import time
from typing import TYPE_CHECKING

from aiohttp import web

if TYPE_CHECKING:
    from .app import TelemetryContext


async def prometheus_exporter(request: web.Request) -> web.Response:
    from .app import ctx_key

    ctx: TelemetryContext = request.app[ctx_key]
    out = io.StringIO()
    print("# TYPE asyncio_running_tasks gauge", file=out)
    now = time.time_ns() // 1_000_000  # unix timestamp in msec
    # The aiomonitor UI runs in a thread, so the pid is the monitored program's.
    pid = os.getpid()
    all_task_count = len(asyncio.all_tasks(ctx.monitor._monitored_loop))
    print(
        'asyncio_running_tasks{pid="%d"} %d %d' % (pid, all_task_count, now), file=out
    )
    # TODO: count per name of explicitly named tasks (using labels)
    return web.Response(body=out.getvalue(), content_type="text/plain")
