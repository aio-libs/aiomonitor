"""
Keyset pagination helpers for the task lists.

A page is selected with only the cheap sort keys of the items, so that callers can
defer the expensive formatting to the items in the selected page.
The cursor carries the sort spec and the key of the last item in the previous page,
so it remains valid even when that item has disappeared in the meantime.
"""

from __future__ import annotations

import base64
import heapq
import json
from dataclasses import dataclass
from operator import itemgetter
from typing import (
    Callable,
    Iterable,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
    cast,
)

__all__ = (
    "SortKey",
    "SortOrder",
    "Cursor",
    "InvalidCursor",
    "resolve_sort",
    "paginate",
)

T = TypeVar("T")
SortKey = Tuple[Union[int, float, str], ...]
SortOrder = Literal["asc", "desc"]


class InvalidCursor(ValueError):
    pass


@dataclass(frozen=True)
class Cursor:
    sort_by: str
    sort_order: SortOrder
    last_key: SortKey

    def encode(self) -> str:
        payload = json.dumps(
            [self.sort_by, self.sort_order, list(self.last_key)],
            separators=(",", ":"),
        )
        return base64.urlsafe_b64encode(payload.encode()).rstrip(b"=").decode()

    @classmethod
    def decode(cls, value: str) -> Cursor:
        try:
            raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
            sort_by, sort_order, last_key = json.loads(raw)
        except (ValueError, TypeError) as e:
            raise InvalidCursor("Malformed cursor") from e
        if (
            not isinstance(sort_by, str)
            or sort_order not in ("asc", "desc")
            or not isinstance(last_key, list)
            or not last_key
            or not all(
                isinstance(v, (int, float, str)) and not isinstance(v, bool)
                for v in last_key
            )
        ):
            raise InvalidCursor("Malformed cursor")
        return cls(sort_by, sort_order, tuple(last_key))


def resolve_sort(
    *,
    cursor: Optional[str],
    sort_by: Optional[str],
    sort_order: Optional[str],
    allowed_keys: Sequence[str],
    default_key: str,
) -> Tuple[str, SortOrder, Optional[SortKey]]:
    """
    Determine the effective sort spec and the keyset boundary.
    When a cursor is given, its embedded sort spec takes precedence over the explicit
    arguments so that subsequent pages stay consistent with the first page.
    """
    if cursor:
        decoded = Cursor.decode(cursor)
        if decoded.sort_by not in allowed_keys:
            raise InvalidCursor("Malformed cursor")
        return decoded.sort_by, decoded.sort_order, decoded.last_key
    sort_by = sort_by or default_key
    if sort_by not in allowed_keys:
        raise ValueError(
            f"Unsupported sort key: {sort_by!r} (allowed: {', '.join(allowed_keys)})"
        )
    sort_order = sort_order or "asc"
    if sort_order not in ("asc", "desc"):
        raise ValueError(f"Unsupported sort order: {sort_order!r}")
    return sort_by, cast(SortOrder, sort_order), None


def paginate(
    items: Iterable[T],
    key: Callable[[T], SortKey],
    *,
    limit: Optional[int],
    descending: bool,
    after: Optional[SortKey] = None,
) -> Tuple[List[T], Optional[SortKey]]:
    """
    Select up to ``limit`` items following the ``after`` key in the given order.
    Keys must be unique (e.g., include the item ID as the last element).
    Returns the page and the key of its last item if more items remain.

    It takes O(N log limit) time instead of fully sorting the items.
    """
    if limit is not None and limit < 1:
        raise ValueError("limit must be a positive integer")
    keyed: Iterable[Tuple[SortKey, T]] = ((key(item), item) for item in items)
    if after is not None:
        boundary = after
        if descending:
            keyed = (pair for pair in keyed if pair[0] < boundary)
        else:
            keyed = (pair for pair in keyed if pair[0] > boundary)
    try:
        if limit is None:
            page = sorted(keyed, key=itemgetter(0), reverse=descending)
            return [item for _, item in page], None
        select = heapq.nlargest if descending else heapq.nsmallest
        page = select(limit + 1, keyed, key=itemgetter(0))
    except TypeError as e:
        if after is None:
            raise
        # The cursor key has a different shape from the actual sort keys.
        raise InvalidCursor("Malformed cursor") from e
    if len(page) > limit:
        page = page[:limit]
        return [item for _, item in page], page[-1][0]
    return [item for _, item in page], None
