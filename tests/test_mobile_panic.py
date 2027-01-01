"""Mobile panic XML parsing and class resolution."""

from __future__ import annotations

import pytest

from custom_components.alarmdotcom.mobile_video import (
    panic_type_id,
    parse_panic_items,
    parse_start_panic_response,
    resolve_panic_class_id,
)


def test_panic_type_id_aliases() -> None:
    """panic_type accepts common names and treats aux as fire."""
    assert panic_type_id("fire") == 1
    assert panic_type_id("AUX") == 1
    assert panic_type_id("unknown") is None


def test_parse_panic_items() -> None:
    """Dashboard/login XML panic nodes map to pcid/ptid fields."""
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
    """StartPanic spr success flag and panic id are parsed."""
    xml = '<spr s="true" pid="42" ts="0"/>'
    assert parse_start_panic_response(xml) == {
        "success": True,
        "panic_id": 42,
        "token_status": 0,
    }


def test_parse_start_panic_response_failure() -> None:
    """StartPanic spr s=false is not treated as success."""
    xml = '<spr s="false" pid="0" ts="0"/>'
    assert parse_start_panic_response(xml)["success"] is False


def test_resolve_panic_class_id_match() -> None:
    """PanicClassId is chosen by matching panic_type_id."""
    items = [
        {"panic_class_id": 1, "panic_type_id": 0},
        {"panic_class_id": 5, "panic_type_id": 1},
    ]
    assert resolve_panic_class_id(items, panic_type_id=1, panic_class_id=None) == 5


def test_resolve_panic_class_id_explicit() -> None:
    """An explicit panic_class_id bypasses dashboard metadata."""
    assert resolve_panic_class_id([], panic_type_id=1, panic_class_id=7) == 7


def test_resolve_panic_class_id_missing() -> None:
    """Missing metadata raises when panic_class_id cannot be inferred."""
    with pytest.raises(ValueError, match="no panic classes"):
        resolve_panic_class_id([], panic_type_id=1, panic_class_id=None)
