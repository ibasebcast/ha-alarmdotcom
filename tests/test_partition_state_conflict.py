"""Cached REST snapshots must not produce false definitive panel states."""

import asyncio
import time
from unittest.mock import MagicMock

import pytest
from _pyalarmdotcomajax.controllers import partitions
from _pyalarmdotcomajax.models.jsonapi import Resource
from _pyalarmdotcomajax.models.partition import PartitionState


def snapshot(state, **attrs):
    return Resource.from_dict({
        "type": "devices/partition", "id": "panel",
        "attributes": {"state": state.value, "desiredState": state.value, **attrs},
    })


@pytest.mark.parametrize("event,stale", [
    (PartitionState.DISARMED, PartitionState.ARMED_AWAY),
    (PartitionState.ARMED_STAY, PartitionState.DISARMED),
])
async def test_conflicting_snapshot_is_unknown_and_rechecked(monkeypatch, event, stale):
    controller = partitions.PartitionController(MagicMock())
    controller._resources["panel"] = MagicMock()
    controller._recent_partition_events["panel"] = (event, time.monotonic())
    monkeypatch.setattr(partitions, "PARTITION_CONFLICT_RECHECK_S", 0)
    raw = snapshot(stale)
    qualified = controller._prepare_refresh_resource(raw, time.monotonic())
    assert qualified.attributes["state"] == PartitionState.UNKNOWN.value
    assert qualified.attributes["stateConflict"] is True
    assert raw.attributes["state"] == stale.value
    assert raw is not qualified
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    controller._bridge.request_reconcile.assert_called_once_with("partition state disagreement")
    fresh = snapshot(event)
    assert controller._prepare_refresh_resource(fresh, time.monotonic()) is fresh
    controller.cancel_state_rechecks()


async def test_expired_event_and_alarm_reports_are_not_suppressed():
    controller = partitions.PartitionController(MagicMock())
    controller._resources["panel"] = MagicMock()
    controller._recent_partition_events["panel"] = (PartitionState.DISARMED, time.monotonic())
    alarm = snapshot(PartitionState.ARMED_AWAY, hasActiveAlarm=True)
    assert controller._prepare_refresh_resource(alarm, time.monotonic()) is alarm
    transition = snapshot(PartitionState.DISARMED, desiredState=PartitionState.ARMED_AWAY.value)
    assert controller._prepare_refresh_resource(transition, time.monotonic()) is transition
    controller._recent_partition_events["panel"] = (PartitionState.DISARMED, time.monotonic() - 181)
    raw = snapshot(PartitionState.ARMED_AWAY)
    assert controller._prepare_refresh_resource(raw, time.monotonic()) is raw
    assert "panel" not in controller._recent_partition_events
    controller.cancel_state_rechecks()
