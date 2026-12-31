"""Mobile panic XML parsing and class resolution."""

from __future__ import annotations

import pytest

from custom_components.alarmdotcom.mobile_video import (
    parse_panic_items,
    parse_start_panic_response,
    panic_type_id,
    resolve_panic_class_id,
)


def test_panic_type_id_aliases() -> None:
    assert panic_type_id("fire") == 1
    assert panic_type_id("AUX") == 1
    assert panic_type_id("unknown") is None


def test_parse_panic_items() -> None:
    xml = "<root><panic pid=\"9\" pcid=\"3\" ptid=\"1\" pd=\"Fire\"/></root>"
    items = parse_panic_items(xml)
    assert items == [
        {
            "panic_id": 9,
            "panic_class_id": 3,
            "panic_type_id": 1,
            "description": "Fire",
        }
    ]


def test_parse_start_panic_response_success() -> None:
    xml = '<spr s="true" pid="42" ts="0"/>'
    assert parse_start_panic_response(xml) == {"success": True, "panic_id": 42, "token_status": 0}


def test_parse_start_panic_response_failure() -> None:
    xml = '<spr s="false" pid="0" ts="0"/>'
    assert parse_start_panic_response(xml)["success"] is False


def test_resolve_panic_class_id_match() -> None:
    items = [
        {"panic_class_id": 1, "panic_type_id": 0},
        {"panic_class_id": 5, "panic_type_id": 1},
    ]
    assert resolve_panic_class_id(items, panic_type_id=1, panic_class_id=None) == 5


def test_resolve_panic_class_id_explicit() -> None:
    assert resolve_panic_class_id([], panic_type_id=1, panic_class_id=7) == 7


def test_resolve_panic_class_id_missing() -> None:
    with pytest.raises(ValueError):
        resolve_panic_class_id([], panic_type_id=1, panic_class_id=None)
