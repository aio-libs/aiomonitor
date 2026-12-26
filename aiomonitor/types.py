from __future__ import annotations

import sys
import traceback
from dataclasses import dataclass
from typing import List, NamedTuple, Optional, Sequence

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

# The keys to group the running tasks in their summary.
TASK_SUMMARY_GROUP_KEYS = ("coro", "created_location")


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


@dataclass
class TaskGroupCount:
    key: str
    count: int


@dataclass
class TaskSummary:
    group_by: str
    groups: Sequence[TaskGroupCount]
    total_tasks: int
    total_groups: int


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
