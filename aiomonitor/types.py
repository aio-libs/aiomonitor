from __future__ import annotations

import sys
import traceback
from dataclasses import dataclass
from typing import List, NamedTuple, Optional

if sys.version_info >= (3, 11):
    from enum import StrEnum
else:
    from backports.strenum import StrEnum


# The fields of FormattedLiveTaskInfo usable as the sort key of the running task list.
LIVE_TASK_SORT_KEYS = ("task_id", "state", "name", "coro", "created_location", "since")
# The fields of FormattedTerminatedTaskInfo usable as the sort key of the terminated
# task list.
TERMINATED_TASK_SORT_KEYS = (
    "task_id",
    "name",
    "coro",
    "started_since",
    "terminated_since",
)


@dataclass
class FormattedLiveTaskInfo:
    task_id: str
    state: str
    name: str
    coro: str
    created_location: str
    since: str


@dataclass
class FormattedTerminatedTaskInfo:
    task_id: str
    name: str
    coro: str
    started_since: str
    terminated_since: str


class FormatItemTypes(StrEnum):
    HEADER = "header"
    CONTENT = "content"


class FormattedStackItem(NamedTuple):
    type: FormatItemTypes
    content: str


@dataclass
class TerminatedTaskInfo:
    id: str
    name: str
    coro: str
    started_at: float
    terminated_at: float
    cancelled: bool
    termination_stack: Optional[List[traceback.FrameSummary]] = None
    canceller_stack: Optional[List[traceback.FrameSummary]] = None
    exc_repr: Optional[str] = None
    persistent: bool = False


@dataclass
class CancellationChain:
    target_id: str
    canceller_id: str
    canceller_stack: Optional[List[traceback.FrameSummary]] = None
