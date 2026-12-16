"""Reject duplicate systems before their service devices enter the registry."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

import custom_components.alarmdotcom as component
from custom_components.alarmdotcom.const import DOMAIN
from custom_components.alarmdotcom.hub import AlarmHub


def _bridge(system_id):
    """Supply read-only initialized data without logging into a real account."""
    api = MagicMock()
    api.initialize = AsyncMock()
    api.close = AsyncMock()
    api.start_event_monitoring = AsyncMock()
    api.active_system = SimpleNamespace(id=system_id, name="Synthetic system")
    api.locks = []
    return api


async def test_duplicate_real_hub_initialization_does_not_leave_registry_device(hass):
    """Exercise actual hub initialization, HA setup failure and device persistence."""
    registry = dr.async_get(hass)
    first, second = [MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"}) for _ in range(2)]
    for entry in (first, second):
        entry.add_to_hass(hass)
    bridges = [_bridge("synthetic-system"), _bridge("synthetic-system")]
    camera = MagicMock(owns_session=False, ajax_key="synthetic")
    camera.close = AsyncMock()
    with (
        patch("custom_components.alarmdotcom.hub._AlarmBridgeWithHeartbeat", side_effect=bridges),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=camera),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True),
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        assert await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()
        if second.state == ConfigEntryState.NOT_LOADED:
            assert not await hass.config_entries.async_setup(second.entry_id)
        assert first.state == ConfigEntryState.LOADED
        assert second.state == ConfigEntryState.SETUP_ERROR
        assert len(dr.async_entries_for_config_entry(registry, first.entry_id)) == 1
        assert dr.async_entries_for_config_entry(registry, second.entry_id) == []
        bridges[1].close.assert_awaited_once()
        bridges[0].close.assert_not_awaited()
        await hass.config_entries.async_unload(first.entry_id)
        assert not hass.data[DOMAIN + "_system_owners"]


async def test_registration_reuses_existing_device_and_preserves_metadata(hass):
    """The accepted entry keeps its existing registry ID, name and device links."""
    entry = MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    old = registry.async_get_or_create(config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, name="Old name", entry_type=dr.DeviceEntryType.SERVICE)
    registry.async_update_device(old.id, name_by_user="User chosen name")
    child = registry.async_get_or_create(config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-child")}, via_device_id=old.id)
    hub = AlarmHub(hass, entry)
    hub.api = _bridge("synthetic-system")
    hub.register_system_device()
    assert registry.async_get(old.id).name_by_user == "User chosen name"
    assert registry.async_get(child.id).via_device_id == old.id
    assert len(dr.async_entries_for_config_entry(registry, entry.entry_id)) == 2


async def test_registration_failure_closes_session_and_releases_claim_for_retry(hass):
    """A registry error must not leave a live session or permanently reserve the system."""
    entry = MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"})
    entry.add_to_hass(hass)
    api = _bridge("synthetic-system")
    camera = MagicMock(owns_session=False, ajax_key="synthetic")
    camera.close = AsyncMock()
    with (
        patch("custom_components.alarmdotcom.hub._AlarmBridgeWithHeartbeat", return_value=api),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=camera),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True),
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        with patch.object(AlarmHub, "register_system_device", side_effect=OSError("synthetic-registry-error")):
            assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state == ConfigEntryState.SETUP_ERROR
        api.close.assert_awaited_once()
        assert not hass.data[DOMAIN + "_system_owners"]
        assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state == ConfigEntryState.LOADED
        await hass.config_entries.async_unload(entry.entry_id)
        assert not hass.data[DOMAIN + "_system_owners"]


async def test_different_systems_still_register_their_own_hubs(hass):
    """Multiple real systems remain supported without false duplicate rejection."""
    entries = [MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"}) for _ in range(2)]
    for entry in entries:
        entry.add_to_hass(hass)
    bridges = [_bridge("first-system"), _bridge("second-system")]
    camera = MagicMock(owns_session=False, ajax_key="synthetic")
    camera.close = AsyncMock()
    with (
        patch("custom_components.alarmdotcom.hub._AlarmBridgeWithHeartbeat", side_effect=bridges),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=camera),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True),
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        assert await hass.config_entries.async_setup(entries[0].entry_id)
        await hass.async_block_till_done()
        if entries[1].state == ConfigEntryState.NOT_LOADED:
            assert await hass.config_entries.async_setup(entries[1].entry_id)
        assert all(entry.state == ConfigEntryState.LOADED for entry in entries)
        registry = dr.async_get(hass)
        hubs = [dr.async_entries_for_config_entry(registry, entry.entry_id) for entry in entries]
        assert all(len(devices) == 1 for devices in hubs)
        assert hubs[0][0].id != hubs[1][0].id
        for entry in entries:
            await hass.config_entries.async_unload(entry.entry_id)
        assert not hass.data[DOMAIN + "_system_owners"]
