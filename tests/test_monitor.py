from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import io
import socket
import sys
import unittest.mock
from typing import Sequence

import click
import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

import aiomonitor.termui.commands
from aiomonitor import Monitor, start_monitor
from aiomonitor.termui.commands import (
    auto_command_done,
    command_done,
    current_monitor,
    current_stdout,
    custom_help_option,
    monitor_cli,
    print_ok,
)
from aiomonitor.webui.app import init_webui


@contextlib.contextmanager
def monitor_common(readonly: bool = False):
    def make_baz():
        return "baz"

    locals_ = {"foo": "bar", "make_baz": make_baz}
    # In the tests, we reuse the pytest's event loop as the monitored loop.
    # Because of this, all cross-loop coroutine invocations should use the following
    # pattern in both tests and the monitor/termui implementation:
    # > fut = asyncio.wrap_future(asyncio.run_coroutine_threadsafe(...))
    # > await fut
    test_loop = asyncio.get_running_loop()
    mon = Monitor(test_loop, locals=locals_, readonly=readonly)
    with mon:
        yield mon


@pytest.fixture
async def monitor(request, event_loop):
    with monitor_common() as monitor_instance:
        yield monitor_instance


@pytest.fixture
async def readonly_monitor(request, event_loop):
    with monitor_common(readonly=True) as monitor_instance:
        yield monitor_instance


def get_task_ids(event_loop):
    return [id(t) for t in asyncio.all_tasks(loop=event_loop)]


class BufferedOutput(DummyOutput):
    def __init__(self) -> None:
        self._buffer = io.StringIO()

    def write(self, data: str) -> None:
        self._buffer.write(data)

    def write_raw(self, data: str) -> None:
        self._buffer.write(data)


async def invoke_command(
    monitor: Monitor,
    args: Sequence[str],
) -> str:
    dummy_stdout = BufferedOutput()
    current_monitor_token = current_monitor.set(monitor)
    current_stdout_token = current_stdout.set(dummy_stdout._buffer)

    async def _ui_create_event() -> asyncio.Event:
        return asyncio.Event()

    fut = asyncio.run_coroutine_threadsafe(_ui_create_event(), monitor._ui_loop)
    command_done_event: asyncio.Event = await asyncio.wrap_future(fut)
    command_done_token = command_done.set(command_done_event)
    try:
        with unittest.mock.patch.object(
            aiomonitor.termui.commands,
            "print_formatted_text",
            functools.partial(
                aiomonitor.termui.commands.print_formatted_text, output=dummy_stdout
            ),
        ):
            ctx = contextvars.copy_context()
            ctx.run(
                monitor_cli.main,
                args,
                prog_name="",
                obj=monitor,
                standalone_mode=False,  # type: ignore
            )
            # If Click raises UsageError before running the command,
            # there will be no one to set command_done_event.
            # In this case, the error is propagated to the upper stack
            # immediately here.
            fut = asyncio.run_coroutine_threadsafe(
                command_done_event.wait(),  # type: ignore
                monitor._ui_loop,
            )
            await asyncio.wrap_future(fut)
    finally:
        command_done.reset(command_done_token)
        current_stdout.reset(current_stdout_token)
        current_monitor.reset(current_monitor_token)
    with contextlib.closing(dummy_stdout._buffer):
        return dummy_stdout._buffer.getvalue()


@pytest.fixture(params=[True, False], ids=["console:True", "console:False"])
def console_enabled(request):
    return request.param


@pytest.mark.asyncio
async def test_ctor(event_loop, console_enabled):
    with Monitor(event_loop, console_enabled=console_enabled):
        await asyncio.sleep(0.01)

    with start_monitor(event_loop, console_enabled=console_enabled) as m:
        await asyncio.sleep(0.01)
    assert m.closed

    m = Monitor(event_loop, console_enabled=console_enabled)
    m.start()
    try:
        await asyncio.sleep(0.01)
    finally:
        m.close()
        m.close()  # make sure call is idempotent
    assert m.closed

    m = Monitor(event_loop, console_enabled=console_enabled)
    m.start()
    with m:
        await asyncio.sleep(0.01)
    assert m.closed

    # make sure that monitor inside async func can exit correctly
    with Monitor(event_loop, console_enabled=console_enabled):
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse_port_available", [True, False])
async def test_webui_without_reuse_port(monkeypatch, unused_port, reuse_port_available):
    if not reuse_port_available:
        monkeypatch.delattr(socket, "SO_REUSEPORT", raising=False)
    mon = Monitor(
        asyncio.get_running_loop(),
        termui_port=unused_port(),
        webui_port=unused_port(),
        console_enabled=False,
    )
    ui_task = asyncio.create_task(mon._ui_main_async())

    async def wait_started():
        while not mon._ui_started.is_set():
            if ui_task.done():
                await ui_task
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(wait_started(), timeout=5)
        async with ClientSession() as client:
            async with client.get(f"http://127.0.0.1:{mon._webui_port}/") as response:
                assert response.status == 200
    finally:
        ui_task.cancel()
        await asyncio.gather(ui_task, return_exceptions=True)
        # Startup can fail before the UI coroutine's shutdown handler is entered.
        mon._ui_termination_handler_task.cancel()
        mon._ui_cancellation_handler_task.cancel()
        await asyncio.gather(
            mon._ui_termination_handler_task,
            mon._ui_cancellation_handler_task,
            return_exceptions=True,
        )


@pytest.mark.asyncio
async def test_basic_monitor(event_loop, monitor: Monitor):
    resp = await invoke_command(monitor, ["help"])
    assert "Commands:" in resp

    with pytest.raises(click.UsageError):
        await invoke_command(monitor, ["xxx"])

    resp = await invoke_command(monitor, ["ps"])
    assert "Task" in resp

    with pytest.raises(click.UsageError):
        await invoke_command(monitor, ["ps", "123"])

    resp = await invoke_command(monitor, ["signal", "name"])
    assert "Unknown signal" in resp

    resp = await invoke_command(monitor, ["stacktrace"])
    assert "self.run_forever()" in resp

    resp = await invoke_command(monitor, ["w", "123"])
    assert "No task 123" in resp

    resp = await invoke_command(monitor, ["where", "123"])
    assert "No task 123" in resp

    with pytest.raises(click.UsageError):
        await invoke_command(monitor, ["c", "123"])

    resp = await invoke_command(monitor, ["cancel", "123"])
    assert "Invalid or non-existent task ID" in resp

    resp = await invoke_command(monitor, ["ca", "123"])
    assert "Invalid or non-existent task ID" in resp


myvar = contextvars.ContextVar("myvar", default=42)


@pytest.mark.asyncio
async def test_monitor_task_factory(event_loop):
    async def do():
        await asyncio.sleep(0)
        myself = asyncio.current_task()
        assert myself is not None
        assert myself.get_name() == "mytask"

    with Monitor(event_loop, console_enabled=False, hook_task_factory=True):
        t = asyncio.create_task(do(), name="mytask")
        await t


@pytest.mark.skipif(
    sys.version_info < (3, 11),
    reason="The context argument of asyncio.create_task() is added in Python 3.11",
)
@pytest.mark.asyncio
async def test_monitor_task_factory_with_context():
    ctx = contextvars.Context()
    # This context is bound at the outermost scope,
    # and inside it the initial value of myvar is kept intact.

    async def do():
        await asyncio.sleep(0)
        assert myvar.get() == 42  # we are referring the outer context
        myself = asyncio.current_task()
        assert myself is not None
        assert myself.get_name() == "mytask"

    myvar.set(99)  # override in the current task's context
    event_loop = asyncio.get_running_loop()
    with Monitor(event_loop, console_enabled=False, hook_task_factory=True):
        t = asyncio.create_task(do(), name="mytask", context=ctx)
        await t
    assert myvar.get() == 99


@pytest.mark.asyncio
async def test_cancel_where_tasks(
    monitor: Monitor,
) -> None:
    async def sleeper():
        await asyncio.sleep(100)  # xxx

    test_loop = monitor._monitored_loop
    t = test_loop.create_task(sleeper())
    t_id = id(t)
    await asyncio.sleep(0.1)

    task_ids = get_task_ids(test_loop)
    assert len(task_ids) > 0
    assert t_id in task_ids
    resp = await invoke_command(monitor, ["where", str(t_id)])
    assert "Task" in resp
    resp = await invoke_command(monitor, ["cancel", str(t_id)])
    assert "Cancelled task" in resp
    assert t.done()


@pytest.mark.asyncio
async def test_monitor_with_console(monitor: Monitor) -> None:
    with create_pipe_input() as pipe_input:
        stdout_buf = BufferedOutput()
        with create_app_session(input=pipe_input, output=stdout_buf):

            async def _interact():
                await asyncio.sleep(0.2)
                try:
                    pipe_input.send_text("await asyncio.sleep(0.1, result=333)\r\n")
                    pipe_input.flush()
                    await asyncio.sleep(0.1)
                    pipe_input.send_text("foo\r\n")
                    pipe_input.flush()
                    await asyncio.sleep(0.4)
                    resp = stdout_buf._buffer.getvalue()
                    assert "This console is running in an asyncio event loop." in resp
                    assert "333" in resp
                    assert "bar" in resp
                finally:
                    pipe_input.send_text("exit()\r\n")

            t = asyncio.create_task(_interact())
            await invoke_command(monitor, ["console"])
            await t
    # Check if we are back to the original shell.
    resp = await invoke_command(monitor, ["help"])
    assert "Commands" in resp


@pytest.mark.asyncio
async def test_custom_monitor_command(monitor: Monitor):
    @monitor_cli.command(name="something")
    @click.argument("arg")
    @custom_help_option
    @auto_command_done
    def do_something(ctx: click.Context, arg: str) -> None:
        print_ok(f"doing something with {arg}")

    resp = await invoke_command(monitor, ["something", "someargument"])
    assert "doing something with someargument" in resp


async def _create_sleeper_task(monitor: Monitor) -> tuple[asyncio.Task[None], int]:
    async def sleeper() -> None:
        await asyncio.sleep(100)

    t = monitor._monitored_loop.create_task(sleeper())
    t_id = id(t)
    await asyncio.sleep(0.1)
    return t, t_id


@pytest.mark.asyncio
async def test_readonly_cancel_termui(readonly_monitor: Monitor) -> None:
    t, t_id = await _create_sleeper_task(readonly_monitor)
    resp = await invoke_command(readonly_monitor, ["cancel", str(t_id)])
    assert "not available in read-only mode" in resp
    assert not t.done()
    t.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await t


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command", [["signal", "SIGUSR1"], ["console"]], ids=["signal", "console"]
)
async def test_readonly_simple_termui_commands(
    readonly_monitor: Monitor, command: list[str]
) -> None:
    # Mock os.kill so that a regression cannot send a real signal to pytest.
    with unittest.mock.patch("aiomonitor.termui.commands.os.kill") as mock_kill:
        resp = await invoke_command(readonly_monitor, command)
    assert "not available in read-only mode" in resp
    mock_kill.assert_not_called()


@pytest.mark.asyncio
async def test_readonly_cancel_monitored_task(readonly_monitor: Monitor) -> None:
    t, t_id = await _create_sleeper_task(readonly_monitor)
    with pytest.raises(PermissionError, match="read-only mode"):
        await readonly_monitor.cancel_monitored_task(t_id)
    assert not t.done()
    t.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await t


@pytest.mark.asyncio
async def test_readonly_ps_still_works(readonly_monitor: Monitor) -> None:
    resp = await invoke_command(readonly_monitor, ["ps"])
    assert "tasks running" in resp


@pytest.mark.asyncio
@pytest.mark.parametrize("readonly", [True, False])
async def test_readonly_ctor(readonly: bool) -> None:
    test_loop = asyncio.get_running_loop()
    with Monitor(test_loop, readonly=readonly) as m:
        assert m._readonly is readonly
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_readonly_cancel_webui(readonly_monitor: Monitor) -> None:
    app = await init_webui(readonly_monitor)
    async with TestClient(TestServer(app)) as client:
        resp = await client.delete("/api/task", params={"task_id": "123"})
        assert resp.status == 403
        data = await resp.json()
        assert "read-only mode" in data["msg"]


@pytest.mark.asyncio
async def test_webui_cancel_allowed_when_not_readonly(monitor: Monitor) -> None:
    app = await init_webui(monitor)
    async with TestClient(TestServer(app)) as client:
        resp = await client.delete("/api/task", params={"task_id": "123"})
        # The request reaches cancel_monitored_task(), which rejects the unknown ID.
        assert resp.status == 404


@contextlib.contextmanager
def monitor_with_allowed_hosts(allowed_hosts: str | Sequence[str]):
    test_loop = asyncio.get_running_loop()
    mon = Monitor(
        test_loop,
        console_enabled=False,
        webui_allowed_hosts=allowed_hosts,
    )
    with mon:
        yield mon


@pytest.mark.asyncio
async def test_webui_rejects_foreign_host(monitor: Monitor) -> None:
    app = await init_webui(monitor)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/", headers={"Host": "attacker.example"})
        assert resp.status == 403
        assert "webui_allowed_hosts" in await resp.text()
        # IP literals and localhost are always accepted.
        for host in ("127.0.0.1", "localhost", "localhost:20102", "[::1]"):
            resp = await client.get("/", headers={"Host": host})
            assert resp.status == 200, host


@pytest.mark.asyncio
async def test_webui_accepts_configured_hosts() -> None:
    allowed_hosts = ["monitor.corp.internal", "*.svc.cluster.local"]
    with monitor_with_allowed_hosts(allowed_hosts) as mon:
        app = await init_webui(mon)
        async with TestClient(TestServer(app)) as client:
            for host in ("monitor.corp.internal:20102", "tasks.svc.cluster.local"):
                resp = await client.get("/", headers={"Host": host})
                assert resp.status == 200, host
            # A wildcard matches subdomains only, and the check is case-insensitive.
            for host in ("svc.cluster.local", "monitor.corp.internal.evil"):
                resp = await client.get("/", headers={"Host": host})
                assert resp.status == 403, host


@pytest.mark.asyncio
async def test_webui_wildcard_disables_the_host_check() -> None:
    with monitor_with_allowed_hosts(["*"]) as mon:
        app = await init_webui(mon)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/", headers={"Host": "attacker.example"})
            assert resp.status == 200


@pytest.mark.asyncio
async def test_webui_rejects_mismatching_origin(monitor: Monitor) -> None:
    app = await init_webui(monitor)
    async with TestClient(TestServer(app)) as client:
        headers = {"Origin": "http://attacker.example"}
        for method, path in (
            ("POST", "/api/task-count"),
            ("DELETE", "/api/task?task_id=123"),
        ):
            resp = await client.request(method, path, headers=headers)
            assert resp.status == 403, method
            assert "does not match the request host" in await resp.text()
        # A matching origin and a request without an origin both pass.
        resp = await client.post(
            "/api/task-count",
            headers={"Origin": f"http://{client.server.host}:{client.server.port}"},
        )
        assert resp.status == 200
        resp = await client.post("/api/task-count")
        assert resp.status == 200


@pytest.mark.asyncio
async def test_webui_rejects_origin_from_another_port(monitor: Monitor) -> None:
    app = await init_webui(monitor)
    async with TestClient(TestServer(app)) as client:
        host, port = client.server.host, client.server.port
        # A page served from the same host on another port is a different
        # origin, e.g. a dev server on localhost:3000 cancelling a task.
        for origin in (
            f"http://{host}:{port + 1}",
            f"http://{host}:3000",
            f"https://{host}:{port}",  # same authority, other scheme
        ):
            resp = await client.post("/api/task-count", headers={"Origin": origin})
            assert resp.status == 403, origin


@pytest.mark.asyncio
async def test_webui_rejects_malformed_origin(monitor: Monitor) -> None:
    app = await init_webui(monitor)
    async with TestClient(TestServer(app)) as client:
        # These used to escape the middleware and become a 500 with a traceback.
        for origin in (
            "http://[",
            "http://[zzz]",
            f"http://{client.server.host}:not-a-port",
            "null",  # the opaque origin of a sandboxed frame
            "",
        ):
            resp = await client.post("/api/task-count", headers={"Origin": origin})
            assert resp.status == 403, origin


@pytest.mark.asyncio
async def test_webui_string_allowed_hosts_is_a_single_pattern() -> None:
    # A bare string is one pattern; splitting it into characters would put a
    # lone "*" in the list and disable the host check.
    with monitor_with_allowed_hosts("*.corp.internal") as mon:
        assert mon._webui_allowed_hosts == ("*.corp.internal",)
        app = await init_webui(mon)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/", headers={"Host": "attacker.example"})
            assert resp.status == 403
            resp = await client.get("/", headers={"Host": "tasks.corp.internal"})
            assert resp.status == 200


@pytest.mark.asyncio
async def test_webui_accepts_listed_origin_behind_proxy() -> None:
    # A proxy that terminates TLS or rewrites Host cannot make the origin
    # comparison succeed, so a listed name is accepted as the Origin too.
    with monitor_with_allowed_hosts(["monitor.example"]) as mon:
        app = await init_webui(mon)
        async with TestClient(TestServer(app)) as client:
            headers = {"Host": "127.0.0.1:20102", "Origin": "https://monitor.example"}
            resp = await client.post("/api/task-count", headers=headers)
            assert resp.status == 200
            resp = await client.delete("/api/task?task_id=123", headers=headers)
            # The request reaches cancel_monitored_task().
            assert resp.status == 404
            # An unlisted origin is still rejected.
            resp = await client.post(
                "/api/task-count",
                headers={
                    "Host": "127.0.0.1:20102",
                    "Origin": "https://attacker.example",
                },
            )
            assert resp.status == 403
