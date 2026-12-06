from __future__ import annotations

import base64
import json

import pytest

from aiomonitor.pagination import Cursor, InvalidCursor, paginate, resolve_sort


def collect_pages(items, *, limit, descending=False, key=lambda x: (x,)):
    pages = []
    after = None
    while True:
        page, after = paginate(
            items, key, limit=limit, descending=descending, after=after
        )
        pages.append(page)
        if after is None:
            return pages


@pytest.mark.parametrize("descending", [False, True])
@pytest.mark.parametrize("count", [0, 1, 9, 10, 11, 25, 30])
def test_paginate_covers_all_items_once(count: int, descending: bool) -> None:
    items = list(range(count))
    pages = collect_pages(items, limit=10, descending=descending)
    flattened = [x for page in pages for x in page]
    assert flattened == sorted(items, reverse=descending)
    # No trailing empty page when the item count is a multiple of the limit.
    assert all(pages) or count == 0
    assert len(pages) == max(1, -(-count // 10))


def test_paginate_with_limit_one_terminates() -> None:
    pages = collect_pages([3, 1, 2], limit=1)
    assert pages == [[1], [2], [3]]


def test_paginate_without_limit() -> None:
    page, next_key = paginate([3, 1, 2], lambda x: (x,), limit=None, descending=True)
    assert page == [3, 2, 1]
    assert next_key is None


def test_paginate_rejects_non_positive_limit() -> None:
    with pytest.raises(ValueError):
        paginate([1], lambda x: (x,), limit=0, descending=False)


def test_paginate_survives_removal_of_boundary_item() -> None:
    items = list(range(10))
    page, after = paginate(items, lambda x: (x,), limit=3, descending=False)
    assert page == [0, 1, 2]
    assert after == (2,)
    items.remove(2)  # the item used as the cursor disappears
    items.remove(3)
    page, after = paginate(
        items, lambda x: (x,), limit=3, descending=False, after=after
    )
    assert page == [4, 5, 6]


def test_paginate_with_mismatched_cursor_key() -> None:
    with pytest.raises(InvalidCursor):
        paginate([1, 2, 3], lambda x: (x,), limit=2, descending=False, after=("str",))


def test_cursor_roundtrip() -> None:
    cursor = Cursor("since", "desc", (0, -123.456, 789))
    encoded = cursor.encode()
    assert "=" not in encoded
    assert Cursor.decode(encoded) == cursor


@pytest.mark.parametrize(
    "value",
    [
        "",
        "!!!",
        "bm90LWpzb24",  # "not-json"
        Cursor("name", "asc", ("a", 1)).encode()[:-2],
    ],
)
def test_cursor_decode_malformed(value: str) -> None:
    with pytest.raises(InvalidCursor):
        Cursor.decode(value)


@pytest.mark.parametrize(
    "payload",
    [
        ["name", "up", ["a", 1]],  # invalid order
        ["name", "asc", []],  # empty key
        ["name", "asc", [True]],  # bool is not a valid key element
        ["name", "asc", [["nested"]]],
        [1, "asc", ["a"]],
    ],
)
def test_cursor_decode_invalid_payload(payload) -> None:
    value = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    with pytest.raises(InvalidCursor):
        Cursor.decode(value)


def test_resolve_sort_defaults() -> None:
    assert resolve_sort(
        cursor=None,
        sort_by=None,
        sort_order=None,
        allowed_keys=("a", "b"),
        default_key="a",
    ) == ("a", "asc", None)


def test_resolve_sort_rejects_unknown_key_and_order() -> None:
    with pytest.raises(ValueError, match="Unsupported sort key"):
        resolve_sort(
            cursor=None,
            sort_by="__class__",
            sort_order=None,
            allowed_keys=("a",),
            default_key="a",
        )
    with pytest.raises(ValueError, match="Unsupported sort order"):
        resolve_sort(
            cursor=None,
            sort_by="a",
            sort_order="sideways",
            allowed_keys=("a",),
            default_key="a",
        )


def test_resolve_sort_prefers_cursor_spec() -> None:
    cursor = Cursor("b", "desc", ("x", 1)).encode()
    assert resolve_sort(
        cursor=cursor,
        sort_by="a",
        sort_order="asc",
        allowed_keys=("a", "b"),
        default_key="a",
    ) == ("b", "desc", ("x", 1))
    with pytest.raises(InvalidCursor):
        resolve_sort(
            cursor=cursor,
            sort_by=None,
            sort_order=None,
            allowed_keys=("a",),
            default_key="a",
        )
