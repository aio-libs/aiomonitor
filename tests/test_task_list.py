from __future__ import annotations

import asyncio
import time
import unittest.mock
from typing import AsyncIterator, List

import pytest
from aiohttp.test_utils import TestClient, TestServer

import aiomonitor.monitor
from aiomonitor import Monitor
from aiomonitor.types import TerminatedTaskInfo
from aiomonitor.webui.app import init_webui


async def _sleeper() -> None:
    await asyncio.sleep(3600)


@pytest.fixture
async def sleepers() -> AsyncIterator[List[asyncio.Task[None]]]:
    tasks: List[asyncio.Task[None]] = []
    yield tasks
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def spawn(sleepers: List[asyncio.Task[None]], count: int, prefix: str) -> None:
    for i in range(count):
        sleepers.append(asyncio.create_task(_sleeper(), name=f"{prefix}-{i:02d}"))


def collect_running(monitor: Monitor, **kwargs) -> List[List[str]]:
    pages = []
    cursor = None
    while True:
        tasks, cursor = monitor.format_running_task_list(
            kwargs.get("filter_", ""), False, cursor=cursor, **kwargs.get("opts", {})
        )
        pages.append([t.name for t in tasks])
        if cursor is None:
            return pages


@pytest.mark.asyncio
async def test_running_task_list_pagination(sleepers) -> None:
    loop = asyncio.get_running_loop()
    monitor = Monitor(loop, console_enabled=False)  # not started
    spawn(sleepers, 25, "pg")
    await asyncio.sleep(0)

    pages = collect_running(monitor, filter_="pg-", opts={"limit": 10})
    assert [len(p) for p in pages] == [10, 10, 5]
    names = [n for p in pages for n in p]
    assert sorted(names) == sorted(t.get_name() for t in sleepers)
    # The default order is the task ID.
    by_id = sorted(sleepers, key=id)
    assert names == [t.get_name() for t in by_id]

    pages = collect_running(
        monitor,
        filter_="pg-",
        opts={"limit": 7, "sort_by": "name", "sort_order": "desc"},
    )
    names = [n for p in pages for n in p]
    assert names == [f"pg-{i:02d}" for i in reversed(range(25))]

    # Without the limit, everything is returned at once.
    tasks, cursor = monitor.format_running_task_list("pg-", False)
    assert len(tasks) == 25
    assert cursor is None


@pytest.mark.asyncio
async def test_running_task_list_cursor_survives_task_termination(sleepers) -> None:
    loop = asyncio.get_running_loop()
    monitor = Monitor(loop, console_enabled=False)  # not started
    spawn(sleepers, 6, "term")
    await asyncio.sleep(0)

    tasks, cursor = monitor.format_running_task_list(
        "term-", False, limit=3, sort_by="name"
    )
    assert [t.name for t in tasks] == ["term-00", "term-01", "term-02"]
    assert cursor is not None
    # Terminate the task used as the cursor boundary.
    boundary = next(t for t in sleepers if t.get_name() == "term-02")
    boundary.cancel()
    await asyncio.gather(boundary, return_exceptions=True)

    tasks, cursor = monitor.format_running_task_list(
        "term-", False, limit=3, cursor=cursor
    )
    assert [t.name for t in tasks] == ["term-03", "term-04", "term-05"]
    assert cursor is None


@pytest.mark.asyncio
async def test_running_task_list_invalid_sort(sleepers) -> None:
    loop = asyncio.get_running_loop()
    monitor = Monitor(loop, console_enabled=False)  # not started
    with pytest.raises(ValueError):
        monitor.format_running_task_list("", False, sort_by="__class__")
    with pytest.raises(ValueError):
        monitor.format_running_task_list("", False, cursor="garbage")


@pytest.mark.asyncio
async def test_running_task_list_formats_only_selected_page(sleepers) -> None:
    loop = asyncio.get_running_loop()
    with Monitor(loop, console_enabled=False, hook_task_factory=True) as monitor:
        spawn(sleepers, 30, "lazy")
        await asyncio.sleep(0)
        with unittest.mock.patch.object(
            aiomonitor.monitor,
            "_filter_raw_stack",
            wraps=aiomonitor.monitor._filter_raw_stack,
        ) as mock_filter_stack:
            tasks, cursor = monitor.format_running_task_list(
                "lazy-", False, limit=5, sort_by="since"
            )
            assert len(tasks) == 5
            assert cursor is not None
            assert mock_filter_stack.call_count == 5
            assert all(t.created_location != "-" for t in tasks)
            # Most recently started first in the ascending "since" order.
            assert [t.name for t in tasks] == [
                f"lazy-{i:02d}" for i in (29, 28, 27, 26, 25)
            ]

            # The created locations are memoized per task.
            monitor.format_running_task_list("lazy-", False, limit=5, sort_by="since")
            assert mock_filter_stack.call_count == 5

            # Sorting by the created location computes it for every candidate once.
            monitor.format_running_task_list(
                "lazy-", False, limit=5, sort_by="created_location"
            )
            assert mock_filter_stack.call_count == 30
        for task in sleepers:
            task.cancel()
        await asyncio.gather(*sleepers, return_exceptions=True)
        sleepers.clear()


def make_terminated_monitor(count: int) -> Monitor:
    monitor = Monitor(asyncio.get_running_loop(), console_enabled=False)
    now = time.perf_counter()
    for i in range(count):
        info = TerminatedTaskInfo(
            id=f"T{i:02d}",
            name=f"done-{i:02d}",
            coro="worker",
            # Started in the reverse order of termination
            started_at=now - 100 + (count - i),
            terminated_at=now - 50 + i,
            cancelled=False,
            persistent=(i % 2 == 0),
        )
        monitor._terminated_tasks[info.id] = info
    return monitor


@pytest.mark.asyncio
async def test_terminated_task_list_pagination() -> None:
    monitor = make_terminated_monitor(12)

    # The default order is the most recently terminated first.
    names: List[str] = []
    cursor = None
    while True:
        tasks, cursor = monitor.format_terminated_task_list(
            "", False, limit=5, cursor=cursor
        )
        names.extend(t.name for t in tasks)
        if cursor is None:
            break
    assert names == [f"done-{i:02d}" for i in reversed(range(12))]

    tasks, _ = monitor.format_terminated_task_list(
        "", False, sort_by="started_since", sort_order="asc"
    )
    assert [t.name for t in tasks] == [f"done-{i:02d}" for i in range(12)]

    tasks, _ = monitor.format_terminated_task_list("", True, sort_by="task_id")
    assert [t.task_id for t in tasks] == [f"T{i:02d}" for i in range(0, 12, 2)]

    with pytest.raises(ValueError):
        # A sort key only valid for the running task list
        monitor.format_terminated_task_list("", False, sort_by="state")


@pytest.fixture
async def webui_client(
    sleepers,
) -> AsyncIterator[TestClient]:
    monitor = Monitor(asyncio.get_running_loop(), console_enabled=False)
    app = await init_webui(monitor)
    async with TestClient(TestServer(app)) as client:
        yield client


@pytest.mark.asyncio
async def test_webui_live_task_list_api(webui_client: TestClient, sleepers) -> None:
    spawn(sleepers, 5, "api")
    await asyncio.sleep(0)

    resp = await webui_client.post(
        "/api/live-tasks", data={"filter": "api-", "limit": "2", "sort_by": "name"}
    )
    assert resp.status == 200
    body = await resp.json()
    assert [t["name"] for t in body["tasks"]] == ["api-00", "api-01"]
    assert body["next_cursor"]

    resp = await webui_client.post(
        "/api/live-tasks",
        data={"filter": "api-", "limit": "10", "cursor": body["next_cursor"]},
    )
    assert resp.status == 200
    body = await resp.json()
    assert [t["name"] for t in body["tasks"]] == ["api-02", "api-03", "api-04"]
    assert body["next_cursor"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"sort_by": "__class__"},
        {"sort_by": "terminated_since"},
        {"sort_order": "sideways"},
        {"cursor": "garbage"},
        {"limit": "0"},
    ],
)
async def test_webui_live_task_list_api_bad_request(
    webui_client: TestClient, data
) -> None:
    resp = await webui_client.post("/api/live-tasks", data=data)
    assert resp.status == 400


@pytest.mark.asyncio
async def test_webui_terminated_task_list_api(webui_client: TestClient) -> None:
    resp = await webui_client.post(
        "/api/terminated-tasks", data={"sort_by": "terminated_since"}
    )
    assert resp.status == 200
    assert (await resp.json()) == {"tasks": [], "next_cursor": None}

    resp = await webui_client.post("/api/terminated-tasks", data={"sort_by": "state"})
    assert resp.status == 400


@pytest.mark.asyncio
async def test_webui_list_page_with_params(webui_client: TestClient) -> None:
    resp = await webui_client.get(
        "/", params={"filter": 'x"</script>', "limit": "5", "sort_by": "name"}
    )
    assert resp.status == 200
    text = await resp.text()
    assert '"</script>' not in text
    assert "limit: 5," in text

    resp = await webui_client.get("/", params={"sort_by": "__class__"})
    assert resp.status == 400


async def _other_sleeper() -> None:
    await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_running_task_summary(sleepers) -> None:
    loop = asyncio.get_running_loop()
    with Monitor(loop, console_enabled=False, hook_task_factory=True) as monitor:
        spawn(sleepers, 5, "sum")
        for i in range(2):
            sleepers.append(asyncio.create_task(_other_sleeper(), name=f"sum-o{i}"))
        await asyncio.sleep(0)

        summary = monitor.summarize_running_tasks("sum-", False)
        assert summary.group_by == "coro"
        assert summary.total_tasks == 7
        assert summary.total_groups == 2
        assert [(g.key, g.count) for g in summary.groups] == [
            ("_sleeper()", 5),
            ("_other_sleeper()", 2),
        ]

        summary = monitor.summarize_running_tasks("sum-", False, limit=1)
        assert len(summary.groups) == 1
        assert summary.total_groups == 2

        summary = monitor.summarize_running_tasks(
            "sum-", False, group_by="created_location"
        )
        # Tasks are created from two distinct lines in this test module.
        assert summary.total_groups == 2
        assert all("test_task_list.py:" in g.key for g in summary.groups)
        assert sorted(g.count for g in summary.groups) == [2, 5]

        with pytest.raises(ValueError):
            monitor.summarize_running_tasks("", False, group_by="name")
        with pytest.raises(ValueError):
            monitor.summarize_running_tasks("", False, limit=0)

        for task in sleepers:
            task.cancel()
        await asyncio.gather(*sleepers, return_exceptions=True)
        sleepers.clear()


@pytest.mark.asyncio
async def test_webui_live_task_summary_api(webui_client: TestClient, sleepers) -> None:
    spawn(sleepers, 3, "wsum")
    await asyncio.sleep(0)

    resp = await webui_client.post("/api/live-task-summary", data={"filter": "wsum-"})
    assert resp.status == 200
    assert await resp.json() == {
        "group_by": "coro",
        "groups": [{"key": "_sleeper()", "count": 3}],
        "total_tasks": 3,
        "total_groups": 1,
        "drilldown": True,
    }

    resp = await webui_client.post(
        "/api/live-task-summary", data={"group_by": "created_location"}
    )
    assert resp.status == 200
    assert (await resp.json())["drilldown"] is False

    resp = await webui_client.post("/api/live-task-summary", data={"group_by": "name"})
    assert resp.status == 400


def test_raw_stack_capture_matches_full_extraction() -> None:
    import sys

    from aiomonitor.utils import (
        _capture_raw_stack,
        _extract_stack_from_frame,
        _materialize_stack,
    )

    frame = sys._getframe()
    full, raw = _extract_stack_from_frame(frame), _capture_raw_stack(frame)
    lazy = _materialize_stack(raw)
    assert [(f.filename, f.lineno, f.name) for f in lazy] == [
        (f.filename, f.lineno, f.name) for f in full
    ]
    # Source lines are looked up on access.
    assert lazy[-1].line == (
        "full, raw = _extract_stack_from_frame(frame), _capture_raw_stack(frame)"
    )


@pytest.mark.asyncio
async def test_running_task_stack_with_raw_creation_stack(sleepers) -> None:
    loop = asyncio.get_running_loop()
    with Monitor(loop, console_enabled=False, hook_task_factory=True) as monitor:
        spawn(sleepers, 1, "stack")
        await asyncio.sleep(0)
        task = sleepers[0]
        items = monitor.format_running_task_stack(str(id(task)))
        content = "".join(item.content for item in items)
        assert "in spawn" in content
        assert (
            'sleepers.append(asyncio.create_task(_sleeper(), name=f"{prefix}-{i:02d}"))'
            in content
        )
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sleepers.clear()
