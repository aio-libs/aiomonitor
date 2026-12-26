from __future__ import annotations

import asyncio
import dataclasses
import sys
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Literal, Mapping, Tuple

if sys.version_info >= (3, 11):
    from enum import StrEnum
else:
    from backports.strenum import StrEnum

from aiohttp import web
from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import Field, field_validator

from ..types import (
    LIVE_TASK_SORT_KEYS,
    TASK_SUMMARY_GROUP_KEYS,
    TERMINATED_TASK_SORT_KEYS,
)
from .utils import APIParams, check_params, invalid_params_error

if TYPE_CHECKING:
    from ..monitor import Monitor


@dataclasses.dataclass
class WebUIContext:
    monitor: Monitor
    jenv: Environment


class TaskTypes(StrEnum):
    RUNNING = "running"
    TERMINATED = "terminated"


class TaskTypeParams(APIParams):
    task_type: TaskTypes = Field(default=TaskTypes.RUNNING)


class TaskIdParams(APIParams):
    task_id: str


class ListFilterParams(APIParams):
    filter: str = Field(default="")
    persistent: bool = Field(default=False)
    limit: int = Field(default=10, gt=0)
    cursor: str | None = Field(default=None)
    # The sort key is validated by the monitor depending on the task type.
    sort_by: str | None = Field(default=None)
    sort_order: Literal["asc", "desc", ""] | None = Field(default=None)


class TaskSummaryParams(APIParams):
    filter: str = Field(default="")
    persistent: bool = Field(default=False)
    group_by: str = Field(default="coro")
    limit: int = Field(default=10, gt=0)

    @field_validator("group_by")
    @classmethod
    def _check_group_by(cls, value: str) -> str:
        if value not in TASK_SUMMARY_GROUP_KEYS:
            raise ValueError(f"unsupported group key: {value!r}")
        return value


class DashboardPageParams(APIParams):
    task_type: TaskTypes = Field(default=TaskTypes.RUNNING)
    filter: str = Field(default="")
    persistent: bool = Field(default=False)
    limit: int = Field(default=10, gt=0)
    sort_by: str | None = Field(default=None)
    sort_order: Literal["asc", "desc", ""] | None = Field(default=None)

    @field_validator("sort_by")
    @classmethod
    def _check_sort_by(cls, value: str | None) -> str | None:
        if value not in (None, "", *LIVE_TASK_SORT_KEYS, *TERMINATED_TASK_SORT_KEYS):
            raise ValueError(f"unsupported sort key: {value!r}")
        return value


@dataclasses.dataclass
class NavigationItem:
    title: str
    current: bool


nav_menus: Mapping[str, NavigationItem] = {
    "/": NavigationItem(
        title="Dashboard",
        current=False,
    ),
    "/about": NavigationItem(
        title="About",
        current=False,
    ),
}


ctx_key = web.AppKey("ctx_key", WebUIContext)


def get_navigation_info(
    route: str,
) -> Tuple[NavigationItem, Mapping[str, NavigationItem]]:
    nav_items: Dict[str, NavigationItem] = {}
    current_item = None
    for path, item in nav_menus.items():
        is_current = path == route
        nav_items[path] = NavigationItem(title=item.title, current=is_current)
        if is_current:
            current_item = item
    if current_item is None:
        raise web.HTTPNotFound
    return current_item, nav_items


async def show_list_page(request: web.Request) -> web.Response:
    ctx: WebUIContext = request.app[ctx_key]
    nav_info, nav_items = get_navigation_info(request.path)
    template = ctx.jenv.get_template("index.html")
    async with check_params(request, DashboardPageParams) as params:
        output = template.render(
            navigation=nav_items,
            page={
                "title": nav_info.title,
            },
            current_list_type=params.task_type,
            list_types=[
                {"id": TaskTypes.RUNNING, "title": "Running"},
                {"id": TaskTypes.TERMINATED, "title": "Terminated"},
            ],
            readonly=ctx.monitor._readonly,
            current_filter=params.filter,
            current_persistent=params.persistent,
            current_limit=params.limit,
            current_sort_by=params.sort_by,
            current_sort_order=params.sort_order,
        )
        return web.Response(body=output, content_type="text/html")


async def show_about_page(request: web.Request) -> web.Response:
    ctx: WebUIContext = request.app[ctx_key]
    nav_info, nav_items = get_navigation_info(request.path)
    template = ctx.jenv.get_template("about.html")
    output = template.render(
        navigation=nav_items,
        page={
            "title": nav_info.title,
        },
    )
    return web.Response(body=output, content_type="text/html")


async def show_trace_page(request: web.Request) -> web.Response:
    ctx: WebUIContext = request.app[ctx_key]
    template = ctx.jenv.get_template("trace.html")
    async with check_params(request, TaskIdParams) as params:
        if request.path.startswith("/trace-running"):
            trace_data = ctx.monitor.format_running_task_stack(params.task_id)
        elif request.path.startswith("/trace-terminated"):
            trace_data = ctx.monitor.format_terminated_task_stack(params.task_id)
        else:
            raise RuntimeError("should not reach here")
        output = template.render(
            navigation=nav_menus,
            page={
                "title": f"Task trace for {params.task_id}",
            },
            trace_data=trace_data,
        )
        return web.Response(body=output, content_type="text/html")


async def get_version(request: web.Request) -> web.Response:
    return web.json_response(
        data={
            "value": version("aiomonitor"),
        }
    )


async def get_task_count(request: web.Request) -> web.Response:
    async with check_params(request, TaskTypeParams) as params:
        ctx: WebUIContext = request.app[ctx_key]
        if params.task_type == TaskTypes.RUNNING:
            count = len(asyncio.all_tasks(ctx.monitor._monitored_loop))
        elif params.task_type == TaskTypes.TERMINATED:
            count = len(ctx.monitor._terminated_history)
        else:
            raise RuntimeError("should not reach here")
        return web.json_response(
            data={
                "value": count,
            }
        )


async def get_live_task_list(request: web.Request) -> web.Response:
    ctx: WebUIContext = request.app[ctx_key]
    async with check_params(request, ListFilterParams) as params:
        try:
            tasks, next_cursor = ctx.monitor.format_running_task_list(
                params.filter,
                params.persistent,
                limit=params.limit,
                cursor=params.cursor or None,
                sort_by=params.sort_by or None,
                sort_order=params.sort_order or None,
            )
        except ValueError as e:
            raise invalid_params_error(str(e)) from None

        return web.json_response(
            data={
                "tasks": [
                    {
                        "task_id": t.task_id,
                        "state": t.state,
                        "name": t.name,
                        "coro": t.coro,
                        "created_location": t.created_location,
                        "since": t.since,
                        "is_root": t.created_location == "-",
                    }
                    for t in tasks
                ],
                "next_cursor": next_cursor,
            }
        )


async def get_live_task_summary(request: web.Request) -> web.Response:
    ctx: WebUIContext = request.app[ctx_key]
    async with check_params(request, TaskSummaryParams) as params:
        summary = ctx.monitor.summarize_running_tasks(
            params.filter,
            params.persistent,
            group_by=params.group_by,
            limit=params.limit,
        )
        return web.json_response(
            data={
                "group_by": summary.group_by,
                "groups": [{"key": g.key, "count": g.count} for g in summary.groups],
                "total_tasks": summary.total_tasks,
                "total_groups": summary.total_groups,
                # Only coroutine groups can be narrowed down with the list filter.
                "drilldown": summary.group_by == "coro",
            }
        )


async def get_terminated_task_list(request: web.Request) -> web.Response:
    ctx: WebUIContext = request.app[ctx_key]
    async with check_params(request, ListFilterParams) as params:
        try:
            tasks, next_cursor = ctx.monitor.format_terminated_task_list(
                params.filter,
                params.persistent,
                limit=params.limit,
                cursor=params.cursor or None,
                sort_by=params.sort_by or None,
                sort_order=params.sort_order or None,
            )
        except ValueError as e:
            raise invalid_params_error(str(e)) from None

        return web.json_response(
            data={
                "tasks": [
                    {
                        "task_id": t.task_id,
                        "name": t.name,
                        "coro": t.coro,
                        "started_since": t.started_since,
                        "terminated_since": t.terminated_since,
                    }
                    for t in tasks
                ],
                "next_cursor": next_cursor,
            }
        )


async def cancel_task(request: web.Request) -> web.Response:
    ctx: WebUIContext = request.app[ctx_key]
    if ctx.monitor._readonly:
        return web.json_response(
            status=403,
            data={"msg": "Cannot cancel tasks in read-only mode"},
        )
    async with check_params(request, TaskIdParams) as params:
        try:
            coro_repr = await ctx.monitor.cancel_monitored_task(params.task_id)
            return web.json_response(
                data={
                    "msg": f"Successfully cancelled {params.task_id}",
                    "detail": coro_repr,
                },
            )
        except ValueError as e:
            return web.json_response(
                status=404,
                data={"msg": repr(e)},
            )


async def init_webui(monitor: Monitor) -> web.Application:
    jenv = Environment(
        loader=PackageLoader("aiomonitor.webui"), autoescape=select_autoescape()
    )
    app = web.Application()
    app[ctx_key] = WebUIContext(
        monitor=monitor,
        jenv=jenv,
    )
    app.router.add_route("GET", "/", show_list_page)
    app.router.add_route("GET", "/about", show_about_page)
    app.router.add_route("GET", "/trace-running", show_trace_page)
    app.router.add_route("GET", "/trace-terminated", show_trace_page)
    app.router.add_route("GET", "/api/version", get_version)
    app.router.add_route("POST", "/api/task-count", get_task_count)
    app.router.add_route("POST", "/api/live-tasks", get_live_task_list)
    app.router.add_route("POST", "/api/live-task-summary", get_live_task_summary)
    app.router.add_route("POST", "/api/terminated-tasks", get_terminated_task_list)
    app.router.add_route("DELETE", "/api/task", cancel_task)
    app.router.add_static("/static", Path(__file__).parent / "static")
    return app
