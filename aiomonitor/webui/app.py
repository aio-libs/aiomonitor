from __future__ import annotations

import asyncio
import dataclasses
import sys
from importlib.metadata import version
from ipaddress import ip_address
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Awaitable,
    Callable,
    Dict,
    Final,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)
from urllib.parse import urlsplit

if sys.version_info >= (3, 11):
    from enum import StrEnum
else:
    from backports.strenum import StrEnum

from aiohttp import web
from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import Field

from .utils import APIParams, check_params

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
allowed_hosts_key = web.AppKey("allowed_hosts_key", tuple)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

STATE_CHANGING_METHODS: Final = frozenset({"POST", "DELETE"})
ALLOWED_HOSTS_WILDCARD: Final = "*"
DEFAULT_PORTS: Final[Mapping[str, int]] = {"http": 80, "https": 443}


def split_authority(authority: str) -> Tuple[str, Optional[int]]:
    """Split a ``Host`` or ``Origin`` authority into its host and explicit port."""
    authority = authority.strip()
    if authority.startswith("["):  # IPv6 literals are bracketed, e.g. [::1]:20102
        host, _, rest = authority[1:].partition("]")
        port = rest.lstrip(":")
    else:
        host, _, port = authority.partition(":")
    host = host.strip().lower().rstrip(".")
    if not port:
        return host, None
    if not port.isdigit():
        raise ValueError(f"{authority!r} has an invalid port")
    return host, int(port)


def is_listed_host(host: str, allowed_hosts: Sequence[str]) -> bool:
    """Check a name against ``webui_allowed_hosts`` only.

    Unlike :func:`is_allowed_host`, this accepts neither IP literals nor
    ``localhost`` implicitly, so it can be used where only an explicit
    operator decision is enough.
    """
    host = host.strip().lower().rstrip(".")
    if not host:
        return False
    for pattern in allowed_hosts:
        pattern = pattern.strip().lower().rstrip(".")
        if pattern == ALLOWED_HOSTS_WILDCARD or pattern == host:
            return True
        if pattern.startswith("*.") and host.endswith(pattern[1:]):
            return True
    return False


def is_allowed_host(host: str, allowed_hosts: Sequence[str]) -> bool:
    """Check a ``Host`` header value against the configured allowed hosts.

    IP literals and ``localhost`` are always accepted: a DNS rebinding attack
    always addresses the monitor through an attacker-controlled name, so a
    request addressed to an IP cannot be a rebinding attack.  DNS names are
    accepted only when listed, and a ``*.`` prefix matches any subdomain.
    """
    host = host.strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip_address(host)
    except ValueError:
        return is_listed_host(host, allowed_hosts)
    return True


def is_same_origin(
    origin: str,
    request_host: str,
    request_port: Optional[int],
    request_secure: bool,
    allowed_hosts: Sequence[str],
) -> bool:
    """Check an ``Origin`` header against the request's own origin.

    Browsers treat the scheme, host and port as the origin, so a page served
    from the same host on another port (a dev server on ``localhost:3000``,
    for example) is a different origin and must not pass.  A reverse proxy that
    terminates TLS or rewrites ``Host`` makes the comparison impossible to win
    from the outside, so a name listed in ``webui_allowed_hosts`` is accepted
    as well.

    Unparseable values, including the opaque ``null`` origin of a sandboxed
    frame, are rejected instead of raising: any client can send them, and a
    ``500`` with a traceback in the log is worse than the ``403`` we mean.
    """
    try:
        parts = urlsplit(origin.strip())
        origin_host, origin_port = split_authority(parts.netloc)
    except ValueError:
        return False
    if not origin_host or parts.scheme not in DEFAULT_PORTS:
        return False
    if is_listed_host(origin_host, allowed_hosts):
        return True
    if origin_host != request_host:
        return False
    request_scheme = "https" if request_secure else "http"
    if parts.scheme != request_scheme:
        return False
    if origin_port is None:
        origin_port = DEFAULT_PORTS[parts.scheme]
    if request_port is None:
        request_port = DEFAULT_PORTS[request_scheme]
    return origin_port == request_port


@web.middleware
async def check_host_and_origin(
    request: web.Request,
    handler: Handler,
) -> web.StreamResponse:
    """Reject requests that do not address the monitor by an allowed name.

    ``X-Forwarded-Host`` is deliberately ignored: behind a reverse proxy that
    rewrites ``Host``, list the proxy's host name in ``webui_allowed_hosts``
    instead.
    """
    allowed_hosts = request.app[allowed_hosts_key]
    try:
        request_host, request_port = split_authority(request.host or "")
    except ValueError:
        request_host, request_port = "", None
    if not is_allowed_host(request_host, allowed_hosts):
        raise web.HTTPForbidden(
            text=(
                f"{request_host} is not an allowed host; add it to webui_allowed_hosts"
            ),
        )
    if request.method in STATE_CHANGING_METHODS:
        origin = request.headers.get("Origin")
        if origin is not None and not is_same_origin(
            origin, request_host, request_port, request.secure, allowed_hosts
        ):
            raise web.HTTPForbidden(
                text=(
                    f"Origin {origin} does not match the request host {request_host}"
                ),
            )
    return await handler(request)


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
    async with check_params(request, TaskTypeParams) as params:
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
        tasks = ctx.monitor.format_running_task_list(
            params.filter,
            params.persistent,
        )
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
                ]
            }
        )


async def get_terminated_task_list(request: web.Request) -> web.Response:
    ctx: WebUIContext = request.app[ctx_key]
    async with check_params(request, ListFilterParams) as params:
        tasks = ctx.monitor.format_terminated_task_list(
            params.filter,
            params.persistent,
        )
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
                ]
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
    app = web.Application(middlewares=[check_host_and_origin])
    app[ctx_key] = WebUIContext(
        monitor=monitor,
        jenv=jenv,
    )
    app[allowed_hosts_key] = tuple(monitor._webui_allowed_hosts)
    app.router.add_route("GET", "/", show_list_page)
    app.router.add_route("GET", "/about", show_about_page)
    app.router.add_route("GET", "/trace-running", show_trace_page)
    app.router.add_route("GET", "/trace-terminated", show_trace_page)
    app.router.add_route("GET", "/api/version", get_version)
    app.router.add_route("POST", "/api/task-count", get_task_count)
    app.router.add_route("POST", "/api/live-tasks", get_live_task_list)
    app.router.add_route("POST", "/api/terminated-tasks", get_terminated_task_list)
    app.router.add_route("DELETE", "/api/task", cancel_task)
    app.router.add_static("/static", Path(__file__).parent / "static")
    return app
