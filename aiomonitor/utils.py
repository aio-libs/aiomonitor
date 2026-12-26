from __future__ import annotations

import asyncio
import functools
import inspect
import linecache
import sys
import traceback
from asyncio.coroutines import _format_coroutine  # type: ignore
from datetime import timedelta
from pathlib import Path
from types import CodeType, FrameType
from typing import Any, Callable, List, Optional, Set, Tuple, TypeVar

from .types import TerminatedTaskInfo

T = TypeVar("T")

# A frame captured as its code object and line number only
RawFrame = Tuple[CodeType, int]


def _format_task(task: "asyncio.Task[Any]") -> str:
    """
    A simpler version of task's repr()
    """
    coro = _format_coroutine(task.get_coro()).partition(" ")[0]
    return f"<Task name={task.get_name()} coro={coro}>"


def _format_terminated_task(tinfo: TerminatedTaskInfo) -> str:
    """
    A simpler version of task's repr()
    """
    status = []
    if tinfo.cancelled:
        status.append("cancelled")
    if tinfo.exc_repr and not tinfo.cancelled:
        status.append(f"exc={tinfo.exc_repr}")
    return f"<TerminatedTask name={tinfo.name} coro={tinfo.coro} {' '.join(status)}>"


# Cached because it is called for every task when listing creation locations,
# while the number of distinct source files is small.
@functools.lru_cache(maxsize=1024)
def _format_filename(filename: str) -> str:
    """
    Simplifies the site-pkg directory path of the given source filename.
    """
    stdlib = (
        f"{sys.prefix}/lib/python{sys.version_info.major}.{sys.version_info.minor}/"
    )
    site_pkg = f"{sys.prefix}/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages/"
    home = f"{Path.home()}/"
    cwd = f"{Path.cwd()}/"
    if filename.startswith(site_pkg):
        return "<sitepkg>/" + filename[len(site_pkg) :]
    if filename.startswith(stdlib):
        return "<stdlib>/" + filename[len(stdlib) :]
    if filename.startswith(cwd):
        return "<cwd>/" + filename[len(cwd) :]
    if filename.startswith(home):
        return "<home>/" + filename[len(home) :]
    return filename


def _format_timedelta(td: timedelta) -> str:
    seconds = int(td.total_seconds())
    periods = [
        ("y", 60 * 60 * 24 * 365),
        ("m", 60 * 60 * 24 * 30),
        ("d", 60 * 60 * 24),
        ("h", 60 * 60),
        (":", 60),
        ("", 1),
    ]
    parts = []
    for period_name, period_seconds in periods:
        period_value, seconds = divmod(seconds, period_seconds)
        if period_name in (":", ""):
            parts.append(f"{period_value:02d}{period_name}")
        else:
            if period_value == 0:
                continue
            parts.append(f"{period_value}{period_name}")
    parts.append(f"{td.microseconds / 1e6:.03f}"[1:])
    return "".join(parts)


def _strip_asyncio_frames(
    stack: List[T],
    describe: Callable[[T], Tuple[str, str]],
) -> List[T]:
    """
    Filters out commonly repeated frames of the asyncio internals from the given stack,
    where ``describe`` returns the filename and the function name of a frame.
    """
    # strip the task factory frame in the vanilla event loop
    if stack and describe(stack[-1]) == ("asyncio/base_events.py", "create_task"):
        stack = stack[:-1]
    # strip the loop.create_task frame
    if stack and describe(stack[-1]) == ("asyncio/tasks.py", "create_task"):
        stack = stack[:-1]
    _cut_idx = 0
    for _cut_idx in range(len(stack) - 1, -1, -1):
        filename, name = describe(stack[_cut_idx])
        # uvloop
        if filename == "asyncio/runners.py" and name == "run":
            break
        # vanilla
        if filename == "asyncio/events.py" and name == "_run":
            break
    return stack[_cut_idx + 1 :]


def _describe_asyncio_frame(filename: str, name: str) -> Tuple[str, str]:
    # Normalize the filename for _strip_asyncio_frames() by checking only the suffixes
    # of interest.
    for suffix in (
        "asyncio/base_events.py",
        "asyncio/tasks.py",
        "asyncio/runners.py",
        "asyncio/events.py",
    ):
        if filename.endswith(suffix):
            return suffix, name
    return filename, name


def _filter_stack(
    stack: List[traceback.FrameSummary],
) -> List[traceback.FrameSummary]:
    """
    Filters out commonly repeated frames of the asyncio internals from the given stack.
    """
    return _strip_asyncio_frames(
        stack, lambda f: _describe_asyncio_frame(f.filename, f.name)
    )


def _filter_raw_stack(raw_stack: List[RawFrame]) -> List[RawFrame]:
    """
    Same as :func:`_filter_stack()` but for a raw stack captured by
    :func:`_capture_raw_stack()`.
    """
    return _strip_asyncio_frames(
        raw_stack, lambda f: _describe_asyncio_frame(f[0].co_filename, f[0].co_name)
    )


def _extract_stack_from_task(
    task: "asyncio.Task[Any]",
) -> List[traceback.FrameSummary]:
    """
    Extracts the stack as a list of FrameSummary objects from an asyncio task.
    """
    frames: List[Any] = []
    coro = task._coro  # type: ignore
    while coro:
        f = getattr(coro, "cr_frame", getattr(coro, "gi_frame", None))
        if f is not None:
            frames.append(f)
        coro = getattr(coro, "cr_await", getattr(coro, "gi_yieldfrom", None))
    extracted_list = []
    checked: Set[str] = set()
    for f in frames:
        lineno = f.f_lineno
        co = f.f_code
        filename = co.co_filename
        name = co.co_name
        if filename not in checked:
            checked.add(filename)
            linecache.checkcache(filename)
        line = linecache.getline(filename, lineno, f.f_globals)
        extracted_list.append(traceback.FrameSummary(filename, lineno, name, line=line))
    return extracted_list


def _extract_stack_from_frame(frame: FrameType) -> List[traceback.FrameSummary]:
    stack = traceback.StackSummary.extract(traceback.walk_stack(frame))
    stack.reverse()
    return stack


def _capture_raw_stack(frame: Optional[FrameType]) -> List[RawFrame]:
    """
    Capture the stack from the given frame, outermost first, as cheaply as possible
    by keeping only the code objects and the line numbers.
    It is suitable for the hot paths like task creation, where most of the captured
    stacks are never displayed.  Use :func:`_materialize_stack()` to format it.
    """
    raw_stack: List[RawFrame] = []
    while frame is not None:
        raw_stack.append((frame.f_code, frame.f_lineno))
        frame = frame.f_back
    raw_stack.reverse()
    return raw_stack


def _materialize_stack(raw_stack: List[RawFrame]) -> List[traceback.FrameSummary]:
    """
    Convert a raw stack captured by :func:`_capture_raw_stack()` into frame summaries.
    The source lines are looked up lazily when accessed.
    """
    return [
        traceback.FrameSummary(
            code.co_filename, lineno, code.co_name, lookup_line=False
        )
        for code, lineno in raw_stack
    ]


def _extract_stack_from_exception(e: BaseException) -> List[traceback.FrameSummary]:
    stack = traceback.StackSummary.extract(traceback.walk_tb(e.__traceback__))
    stack.reverse()
    return stack


def get_default_args(func):
    signature = inspect.signature(func)
    return {
        k: v.default
        for k, v in signature.parameters.items()
        if v.default is not inspect.Parameter.empty
    }
