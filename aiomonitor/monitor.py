from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import functools
import heapq
import logging
import socket
import sys
import textwrap
import threading
import time
import traceback
import weakref
from asyncio.coroutines import _format_coroutine  # type: ignore
from datetime import timedelta
from types import TracebackType
from typing import (
    Any,
    Awaitable,
    Callable,
    Coroutine,
    Dict,
    Final,
    Generator,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    Type,
    TypeVar,
    cast,
)

import janus
from aiohttp import web
from prompt_toolkit.contrib.telnet.server import TelnetServer

from .exceptions import MissingTask
from .pagination import Cursor, SortKey, paginate, resolve_sort
from .task import TracedTask, persistent_coro
from .termui.commands import interact
from .types import (
    LIVE_TASK_SORT_KEYS,
    TASK_SUMMARY_GROUP_KEYS,
    TERMINATED_TASK_SORT_KEYS,
    CancellationChain,
    FormatItemTypes,
    FormattedLiveTaskInfo,
    FormattedStackItem,
    FormattedTerminatedTaskInfo,
    TaskGroupCount,
    TaskSummary,
    TerminatedTaskInfo,
)
from .utils import (
    RawFrame,
    _capture_raw_stack,
    _extract_stack_from_exception,
    _extract_stack_from_task,
    _filter_raw_stack,
    _filter_stack,
    _format_filename,
    _format_task,
    _format_terminated_task,
    _format_timedelta,
    _materialize_stack,
    get_default_args,
)
from .webui.app import init_webui

__all__ = (
    "Monitor",
    "start_monitor",
)

log = logging.getLogger(__name__)

MONITOR_HOST: Final = "127.0.0.1"
MONITOR_TERMUI_PORT: Final = 20101
MONITOR_WEBUI_PORT: Final = 20102
CONSOLE_PORT: Final = 20103

T = TypeVar("T")
T_co = TypeVar("T_co", covariant=True)


def task_by_id(
    taskid: int, loop: asyncio.AbstractEventLoop
) -> "Optional[asyncio.Task[Any]]":
    tasks = asyncio.all_tasks(loop=loop)
    return next(filter(lambda t: id(t) == taskid, tasks), None)


async def cancel_task(task: "asyncio.Task[Any]") -> None:
    with contextlib.suppress(asyncio.CancelledError):
        task.cancel()
        await task


class Monitor:
    prompt: str
    """
    The string that prompts you to enter a command, defaults to ``"monitor >>> "``
    """

    _event_loop_thread_id: Optional[int] = None

    console_locals: Dict[str, Any]
    _termui_tasks: weakref.WeakSet[asyncio.Task[Any]]

    _created_traceback_chains: weakref.WeakKeyDictionary[
        asyncio.Task[Any],
        weakref.ReferenceType[asyncio.Task[Any]],
    ]
    _created_tracebacks: weakref.WeakKeyDictionary[asyncio.Task[Any], List[RawFrame]]
    _terminated_tasks: Dict[str, TerminatedTaskInfo]
    _terminated_history: List[str]
    _termination_info_queue: janus.Queue[TerminatedTaskInfo]
    _canceller_chain: Dict[str, str]
    _canceller_stacks: Dict[str, List[traceback.FrameSummary] | None]
    _cancellation_chain_queue: janus.Queue[CancellationChain]

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        host: str = MONITOR_HOST,
        termui_port: int = MONITOR_TERMUI_PORT,
        webui_port: int = MONITOR_WEBUI_PORT,
        console_port: int = CONSOLE_PORT,
        console_enabled: bool = True,
        hook_task_factory: bool = False,
        max_termination_history: int = 1000,
        locals: Optional[Dict[str, Any]] = None,
        readonly: bool = False,
    ) -> None:
        self._monitored_loop = loop or asyncio.get_running_loop()
        self._host = host
        self._termui_port = termui_port
        self._webui_port = webui_port
        self._console_port = console_port
        self._console_enabled = console_enabled
        if locals is None:
            self.console_locals = {"__name__": "__console__", "__doc__": None}
        else:
            self.console_locals = locals

        self.prompt = "monitor >>> "
        log.info(
            "Starting aiomonitor at telnet://%(host)s:%(tport)d and http://%(host)s:%(wport)d",
            {
                "host": host,
                "tport": termui_port,
                "wport": webui_port,
            },
        )

        self._readonly = readonly

        self._closed = False
        self._started = False
        self._termui_tasks = weakref.WeakSet()

        self._hook_task_factory = hook_task_factory
        self._created_traceback_chains = weakref.WeakKeyDictionary()
        self._created_tracebacks = weakref.WeakKeyDictionary()
        self._terminated_tasks = {}
        self._canceller_chain = {}
        self._canceller_stacks = {}
        self._terminated_history = []
        self._max_termination_history = max_termination_history

        self._ui_started = threading.Event()
        self._ui_thread = threading.Thread(target=self._ui_main, args=(), daemon=True)

    @property
    def host(self) -> str:
        """
        The current hostname to bind the monitor server.
        """
        return self._host

    @property
    def port(self) -> int:
        """
        The port number to bind the monitor server.
        """
        return self._termui_port

    def __repr__(self) -> str:
        name = self.__class__.__name__
        return "<{name}: {host}:{port}>".format(
            name=name, host=self._host, port=self._termui_port
        )

    def start(self) -> None:
        """
        Starts monitoring thread, where telnet server is executed.
        """
        assert not self._closed
        assert not self._started
        self._started = True
        self._original_task_factory = self._monitored_loop.get_task_factory()
        if self._hook_task_factory:
            self._monitored_loop.set_task_factory(self._create_task)
        self._event_loop_thread_id = threading.get_ident()
        self._ui_thread.start()
        self._ui_started.wait()

    @property
    def closed(self) -> bool:
        """
        A flag indicates if monitor was closed, currntly instance of
        :class:`Monitor` can not be reused. For new monitor, new instance
        should be created.
        """
        return self._closed

    def __enter__(self) -> Monitor:
        if not self._started:
            self.start()
        return self

    # exc_type should be Optional[Type[BaseException]], but
    # this runs into https://github.com/python/typing/issues/266
    # on Python 3.5.
    def __exit__(
        self,
        exc_type: Any,
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        self.close()

    def close(self) -> None:
        """
        Joins background thread, and cleans up resources.
        """
        assert self._started, "The monitor must have been started to close it."
        if not self._closed:
            self._ui_loop.call_soon_threadsafe(
                self._ui_forever_future.cancel,
            )
            self._monitored_loop.set_task_factory(self._original_task_factory)
            self._ui_thread.join()
            self._closed = True

    def _get_coro_repr(self, task: asyncio.Task[Any]) -> str:
        if isinstance(task, TracedTask):
            if task._coro_repr is None:
                task._coro_repr = _format_coroutine(task._orig_coro).partition(" ")[0]
            return task._coro_repr
        return _format_coroutine(task.get_coro()).partition(" ")[0]

    def _get_created_location(self, task: asyncio.Task[Any]) -> str:
        # Some values are masked as "-" when they are unavailable
        # if it's the root task/coro or if the task factory is not applied.
        if isinstance(task, TracedTask) and task._created_location is not None:
            return task._created_location
        raw_creation_stack = self._created_tracebacks.get(task)
        if not raw_creation_stack:
            # Don't memoize it because the creation stack may be recorded later.
            return "-"
        # Locate it without materializing the frame summaries.
        creation_stack = _filter_raw_stack(raw_creation_stack)
        if not creation_stack:
            return "-"
        code, lineno = creation_stack[-1]
        created_location = f"{_format_filename(code.co_filename)}:{lineno}"
        if isinstance(task, TracedTask):
            task._created_location = created_location
        return created_location

    def _live_task_sort_key(
        self,
        sort_by: str,
    ) -> Callable[[asyncio.Task[Any]], SortKey]:
        # All keys end with the task ID to make them unique for keyset pagination.
        if sort_by == "task_id":
            return lambda task: (id(task),)
        if sort_by == "state":
            return lambda task: (task._state, id(task))
        if sort_by == "name":
            return lambda task: (task.get_name(), id(task))
        if sort_by == "coro":
            return lambda task: (self._get_coro_repr(task), id(task))
        if sort_by == "created_location":
            return lambda task: (self._get_created_location(task), id(task))
        if sort_by == "since":
            # Ascending "since" means the most recently started first.
            # Tasks without the start time are placed at the end.
            def _since_key(task: asyncio.Task[Any]) -> SortKey:
                started_at = getattr(task, "_started_at", None)
                if started_at is None:
                    return (1, 0.0, id(task))
                return (0, -started_at, id(task))

            return _since_key
        raise ValueError(f"Unsupported sort key: {sort_by!r}")

    def _iter_running_tasks(
        self,
        filter_: str,
        persistent: bool,
    ) -> Iterator[asyncio.Task[Any]]:
        def _match(task: asyncio.Task[Any]) -> bool:
            if persistent:
                # untracked tasks should be skipped when showing persistent ones only
                if not isinstance(task, TracedTask):
                    return False
                if task._orig_coro not in persistent_coro:
                    return False
            if filter_:
                return filter_ in task.get_name() or filter_ in self._get_coro_repr(
                    task
                )
            return True

        return filter(_match, asyncio.all_tasks(loop=self._monitored_loop))

    def format_running_task_list(
        self,
        filter_: str,
        persistent: bool,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
    ) -> Tuple[Sequence[FormattedLiveTaskInfo], str | None]:
        """
        Returns a page of the running tasks and the cursor for the next page
        (None if it is the last page).  Only the selected page is formatted.

        :raises ValueError: if the sort spec or the cursor is invalid.
        """
        sort_by, sort_order, after = resolve_sort(
            cursor=cursor,
            sort_by=sort_by,
            sort_order=sort_order,
            allowed_keys=LIVE_TASK_SORT_KEYS,
            default_key="task_id",
        )

        sort_key = self._live_task_sort_key(sort_by)
        page, last_key = paginate(
            self._iter_running_tasks(filter_, persistent),
            sort_key,
            limit=limit,
            descending=(sort_order == "desc"),
            after=after,
        )
        now = time.perf_counter()
        tasks = []
        for task in page:
            started_at = getattr(task, "_started_at", None)
            if started_at is not None:
                running_since = _format_timedelta(timedelta(seconds=now - started_at))
            else:
                running_since = "-"
            tasks.append(
                FormattedLiveTaskInfo(
                    str(id(task)),
                    task._state,
                    task.get_name(),
                    self._get_coro_repr(task),
                    self._get_created_location(task),
                    running_since,
                )
            )
        next_cursor = (
            Cursor(sort_by, sort_order, last_key).encode()
            if last_key is not None
            else None
        )
        return tasks, next_cursor

    def summarize_running_tasks(
        self,
        filter_: str,
        persistent: bool,
        *,
        group_by: str = "coro",
        limit: int | None = None,
    ) -> TaskSummary:
        """
        Count the running tasks grouped by the coroutine or the created location,
        with the most frequent groups first.  It is more useful than paging through
        the full list to spot leaking tasks when there are many tasks.

        :raises ValueError: if the group key or the limit is invalid.
        """
        if group_by not in TASK_SUMMARY_GROUP_KEYS:
            raise ValueError(
                f"Unsupported group key: {group_by!r} "
                f"(allowed: {', '.join(TASK_SUMMARY_GROUP_KEYS)})"
            )
        if limit is not None and limit < 1:
            raise ValueError("limit must be a positive integer")
        get_key = (
            self._get_coro_repr if group_by == "coro" else self._get_created_location
        )
        counter = collections.Counter(
            get_key(task) for task in self._iter_running_tasks(filter_, persistent)
        )

        def _order(item: Tuple[str, int]) -> Tuple[int, str]:
            return (-item[1], item[0])

        if limit is None:
            top = sorted(counter.items(), key=_order)
        else:
            top = heapq.nsmallest(limit, counter.items(), key=_order)
        return TaskSummary(
            group_by=group_by,
            groups=[TaskGroupCount(key, count) for key, count in top],
            total_tasks=sum(counter.values()),
            total_groups=len(counter),
        )

    @staticmethod
    def _terminated_task_sort_key(
        sort_by: str,
    ) -> Callable[[TerminatedTaskInfo], SortKey]:
        # All keys end with the task ID to make them unique for keyset pagination.
        if sort_by == "task_id":
            return lambda item: (item.id,)
        if sort_by == "name":
            return lambda item: (item.name, item.id)
        if sort_by == "coro":
            return lambda item: (item.coro, item.id)
        if sort_by == "started_since":
            # Ascending "since" means the most recent one first.
            return lambda item: (-item.started_at, item.id)
        if sort_by == "terminated_since":
            return lambda item: (-item.terminated_at, item.id)
        raise ValueError(f"Unsupported sort key: {sort_by!r}")

    def format_terminated_task_list(
        self,
        filter_: str,
        persistent: bool,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
    ) -> Tuple[Sequence[FormattedTerminatedTaskInfo], str | None]:
        """
        Returns a page of the terminated tasks and the cursor for the next page
        (None if it is the last page).  The default order is the most recently
        terminated first.

        :raises ValueError: if the sort spec or the cursor is invalid.
        """
        sort_by, sort_order, after = resolve_sort(
            cursor=cursor,
            sort_by=sort_by,
            sort_order=sort_order,
            allowed_keys=TERMINATED_TASK_SORT_KEYS,
            default_key="terminated_since",
        )

        def _match(item: TerminatedTaskInfo) -> bool:
            if persistent and not item.persistent:
                return False
            if filter_ and (filter_ not in item.coro and filter_ not in item.name):
                return False
            return True

        sort_key = self._terminated_task_sort_key(sort_by)
        page, last_key = paginate(
            filter(_match, self._terminated_tasks.values()),
            sort_key,
            limit=limit,
            descending=(sort_order == "desc"),
            after=after,
        )
        now = time.perf_counter()
        tasks = [
            FormattedTerminatedTaskInfo(
                str(item.id),
                item.name,
                item.coro,
                _format_timedelta(timedelta(seconds=now - item.started_at)),
                _format_timedelta(timedelta(seconds=now - item.terminated_at)),
            )
            for item in page
        ]
        next_cursor = (
            Cursor(sort_by, sort_order, last_key).encode()
            if last_key is not None
            else None
        )
        return tasks, next_cursor

    async def cancel_monitored_task(self, task_id: str | int) -> str:
        if self._readonly:
            raise PermissionError("Cannot cancel tasks in read-only mode")
        task_id_ = int(task_id)
        task = task_by_id(task_id_, self._monitored_loop)
        if task is not None:
            if self._monitored_loop == asyncio.get_running_loop():
                await cancel_task(task)
            else:
                fut = asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(
                        cancel_task(task), loop=self._monitored_loop
                    )
                )
                await fut
            if isinstance(task, TracedTask):
                coro_repr = _format_coroutine(task._orig_coro).partition(" ")[0]
            else:
                coro_repr = _format_coroutine(task.get_coro()).partition(" ")[0]
            return coro_repr
        else:
            raise ValueError("Invalid or non-existent task ID", task_id)

    def format_running_task_stack(
        self,
        task_id: str | int,
    ) -> Sequence[FormattedStackItem]:
        depth = 0
        task_id_ = int(task_id)
        task = task_by_id(task_id_, self._monitored_loop)
        if task is None:
            raise MissingTask(task_id_)
        task_chain: List[asyncio.Task[Any]] = []
        while task is not None:
            task_chain.append(task)
            task_ref = self._created_traceback_chains.get(task)
            task = task_ref() if task_ref is not None else None
        prev_task = None
        formatted_stack_list = []
        for task in reversed(task_chain):
            if depth == 0:
                formatted_stack_list.append(
                    FormattedStackItem(
                        FormatItemTypes.HEADER,
                        (
                            "Stack of the root task or coroutine scheduled "
                            "in the event loop (most recent call last)"
                        ),
                    )
                )
            elif depth > 0:
                assert prev_task is not None
                formatted_stack_list.append(
                    FormattedStackItem(
                        FormatItemTypes.HEADER,
                        (
                            "Stack of %s when creating the next task "
                            "(most recent call last)" % _format_task(prev_task)
                        ),
                    )
                )
            raw_stack = self._created_tracebacks.get(task)
            if raw_stack is None:
                formatted_stack_list.append(
                    FormattedStackItem(
                        FormatItemTypes.CONTENT,
                        (
                            "No stack available (maybe it is a native code, "
                            "a synchronous callback function, "
                            "or the event loop itself)"
                        ),
                    )
                )
            else:
                stack = _materialize_stack(_filter_raw_stack(raw_stack))
                formatted_stack_list.append(
                    FormattedStackItem(
                        FormatItemTypes.CONTENT,
                        textwrap.dedent("".join(traceback.format_list(stack))),
                    )
                )
            prev_task = task
            depth += 1
        task = task_chain[0]
        formatted_stack_list.append(
            FormattedStackItem(
                FormatItemTypes.HEADER,
                "Stack of %s (most recent call last)" % _format_task(task),
            )
        )
        stack = _extract_stack_from_task(task)
        if not stack:
            formatted_stack_list.append(
                FormattedStackItem(
                    FormatItemTypes.CONTENT,
                    "No stack available for %s" % _format_task(task),
                )
            )
        else:
            formatted_stack_list.append(
                FormattedStackItem(
                    FormatItemTypes.CONTENT,
                    textwrap.dedent("".join(traceback.format_list(stack))),
                )
            )
        return formatted_stack_list

    def format_terminated_task_stack(
        self,
        trace_id: str,
    ) -> Sequence[FormattedStackItem]:
        depth = 0
        tinfo_chain: List[TerminatedTaskInfo] = []
        while trace_id is not None:
            tinfo_chain.append(self._terminated_tasks[trace_id])
            trace_id = self._canceller_chain.get(trace_id)  # type: ignore
        prev_tinfo = None
        formatted_stack_list = []
        for tinfo in reversed(tinfo_chain):
            if depth == 0:
                formatted_stack_list.append(
                    FormattedStackItem(
                        FormatItemTypes.HEADER,
                        (
                            "Stack of the root task or coroutine "
                            "scheduled in the event loop"
                            "(most recent call last)"
                        ),
                    )
                )
            elif depth > 0:
                assert prev_tinfo is not None
                formatted_stack_list.append(
                    FormattedStackItem(
                        FormatItemTypes.HEADER,
                        (
                            "Stack of %s when creating the next task "
                            "(most recent call last)"
                            % _format_terminated_task(prev_tinfo)
                        ),
                    )
                )
            stack = tinfo.canceller_stack
            if stack is None:
                formatted_stack_list.append(
                    FormattedStackItem(
                        FormatItemTypes.CONTENT,
                        (
                            "No stack available "
                            "(maybe it is a self-raised cancellation or exception)"
                        ),
                    )
                )
            else:
                stack = _filter_stack(stack)
                formatted_stack_list.append(
                    FormattedStackItem(
                        FormatItemTypes.CONTENT,
                        textwrap.dedent("".join(traceback.format_list(stack))),
                    )
                )
            prev_tinfo = tinfo
            depth += 1
        tinfo = tinfo_chain[0]
        formatted_stack_list.append(
            FormattedStackItem(
                FormatItemTypes.HEADER,
                "Stack of %s (most recent call last)" % _format_terminated_task(tinfo),
            )
        )
        stack = tinfo.termination_stack
        if not stack:
            formatted_stack_list.append(
                FormattedStackItem(
                    FormatItemTypes.CONTENT,
                    (
                        "No stack available for %s (the task has run to completion)"
                        % _format_terminated_task(tinfo)
                    ),
                )
            )
        else:
            formatted_stack_list.append(
                FormattedStackItem(
                    FormatItemTypes.CONTENT,
                    textwrap.dedent("".join(traceback.format_list(stack))),
                )
            )
        return formatted_stack_list

    async def _coro_wrapper(self, coro: Awaitable[T_co]) -> T_co:
        myself = asyncio.current_task()
        assert isinstance(myself, TracedTask)
        try:
            return await coro
        except BaseException as e:
            myself._termination_stack = _extract_stack_from_exception(e)[:-1]
            raise

    def _create_task(
        self,
        loop: asyncio.AbstractEventLoop,
        coro: Coroutine[Any, Any, T_co] | Generator[Any, None, T_co],
        *,
        name: str | None = None,
        context: contextvars.Context | None = None,
    ) -> asyncio.Future[T_co]:
        assert loop is self._monitored_loop
        try:
            parent_task = asyncio.current_task()
        except RuntimeError:
            parent_task = None
        persistent = coro in persistent_coro
        task = TracedTask(
            self._coro_wrapper(coro),  # type: ignore
            termination_info_queue=self._termination_info_queue.sync_q,
            cancellation_chain_queue=self._cancellation_chain_queue.sync_q,
            persistent=persistent,
            loop=self._monitored_loop,
            name=name,  # since Python 3.8
            context=context,  # since Python 3.11
        )
        task._orig_coro = cast(Coroutine[Any, Any, T_co], coro)
        # Capture only the raw frames as it is called for every task creation.
        self._created_tracebacks[task] = _capture_raw_stack(sys._getframe())[
            :-1
        ]  # strip this wrapper method
        if parent_task is not None:
            self._created_traceback_chains[task] = weakref.ref(parent_task)
        return task

    def _ui_main(self) -> None:
        asyncio.run(self._ui_main_async())

    async def _ui_main_async(self) -> None:
        loop = asyncio.get_running_loop()
        self._termination_info_queue = janus.Queue()
        self._cancellation_chain_queue = janus.Queue()
        self._ui_loop = loop
        self._ui_forever_future = loop.create_future()
        self._ui_termination_handler_task = loop.create_task(
            self._ui_handle_termination_updates()
        )
        self._ui_cancellation_handler_task = loop.create_task(
            self._ui_handle_cancellation_updates()
        )
        telnet_server = TelnetServer(
            interact=functools.partial(interact, self),
            host=self._host,
            port=self._termui_port,
        )
        webui_app = await init_webui(self)
        webui_runner = web.AppRunner(webui_app)
        await webui_runner.setup()
        webui_site = web.TCPSite(
            webui_runner,
            str(self._host),
            self._webui_port,
            reuse_port=hasattr(socket, "SO_REUSEPORT"),
        )
        await webui_site.start()
        telnet_server.start()
        await asyncio.sleep(0)
        self._ui_started.set()
        try:
            await self._ui_forever_future
        except asyncio.CancelledError:
            pass
        finally:
            termui_tasks = {*self._termui_tasks}
            for termui_task in termui_tasks:
                termui_task.cancel()
            await asyncio.gather(*termui_tasks, return_exceptions=True)
            self._ui_termination_handler_task.cancel()
            self._ui_cancellation_handler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ui_termination_handler_task
            with contextlib.suppress(asyncio.CancelledError):
                await self._ui_cancellation_handler_task
            await telnet_server.stop()
            await webui_runner.cleanup()

    async def _ui_handle_termination_updates(self) -> None:
        while True:
            try:
                update: TerminatedTaskInfo = (
                    await self._termination_info_queue.async_q.get()
                )
            except asyncio.CancelledError:
                return
            self._terminated_tasks[update.id] = update
            if not update.persistent:
                self._terminated_history.append(update.id)
            # canceller stack is already put in _ui_handle_cancellation_updates()
            if canceller_stack := self._canceller_stacks.pop(update.id, None):
                update.canceller_stack = canceller_stack
            while len(self._terminated_history) > self._max_termination_history:
                removed_id = self._terminated_history.pop(0)
                self._terminated_tasks.pop(removed_id, None)
                self._canceller_chain.pop(removed_id, None)
                self._canceller_stacks.pop(removed_id, None)

    async def _ui_handle_cancellation_updates(self) -> None:
        while True:
            try:
                update: CancellationChain = (
                    await self._cancellation_chain_queue.async_q.get()
                )
            except asyncio.CancelledError:
                return
            self._canceller_stacks[update.target_id] = update.canceller_stack
            self._canceller_chain[update.target_id] = update.canceller_id


def start_monitor(
    loop: asyncio.AbstractEventLoop,
    *,
    monitor_cls: Type[Monitor] = Monitor,
    host: str = MONITOR_HOST,
    port: int = MONITOR_TERMUI_PORT,  # kept the name for backward compatibility
    console_port: int = CONSOLE_PORT,
    webui_port: int = MONITOR_WEBUI_PORT,
    console_enabled: bool = True,
    hook_task_factory: bool = False,
    max_termination_history: Optional[int] = None,
    locals: Optional[Dict[str, Any]] = None,
    readonly: bool = False,
) -> Monitor:
    """
    Factory function, creates instance of :class:`Monitor` and starts
    monitoring thread.

    :param Type[Monitor] monitor: Monitor class to use. This is primarily an
        internal extension hook; custom monitor classes must keep a constructor
        signature compatible with :class:`Monitor`, including ``readonly``.
    :param str host: hostname to serve monitor telnet server
    :param int port: monitor port (terminal UI), by default 20101
    :param int webui_port: monitor port (web UI), by default 20102
    :param int console_port: python REPL port, by default 20103
    :param bool console_enabled: flag indicates if python REPL is requred
        to start with instance of monitor.
    :param dict locals: dictionary with variables exposed in python console
        environment
    :param bool readonly: when True, refuses operations that change the
        monitored application: task cancellation, sending signals, and the
        Python console.  Inspection stays available to anyone who can reach
        the monitor, so this is not access control; see "Usage conditions"
        in the README.
    """
    m = monitor_cls(
        loop,
        host=host,
        termui_port=port,
        webui_port=webui_port,
        console_port=console_port,
        console_enabled=console_enabled,
        hook_task_factory=hook_task_factory,
        max_termination_history=(
            max_termination_history
            if max_termination_history is not None
            else get_default_args(monitor_cls.__init__)["max_termination_history"]
        ),
        locals=locals,
        readonly=readonly,
    )
    m.start()
    return m
