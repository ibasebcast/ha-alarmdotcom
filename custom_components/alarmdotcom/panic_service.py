"""Trigger a mobile panic alarm through the Alarm.com servlet."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .camera_api import AlarmCameraSession
from .const import (
    ATTR_PANIC_CLASS_ID,
    ATTR_PANIC_TYPE,
    ATTR_PARTITION_ID,
    DOMAIN,
    SERVICE_TRIGGER_PANIC,
)
from .mobile_video import MobileVideoClient, panic_type_id, resolve_panic_class_id
from .schema import vol

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required(ATTR_PANIC_TYPE): cv.string,
        vol.Optional(ATTR_PARTITION_ID): cv.string,
        vol.Optional(ATTR_PANIC_CLASS_ID): cv.positive_int,
    }
)


def async_register_panic_service(hass: HomeAssistant) -> None:
    """Register once; each call selects a loaded Alarm.com account."""
    if hass.services.has_service(DOMAIN, SERVICE_TRIGGER_PANIC):
        return

    async def handle(call: ServiceCall) -> ServiceResponse:
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError("Select a loaded Alarm.com configuration entry.")
        hub = entry.runtime_data.hub
        active = getattr(hub.api, "active_system", None)
        if active is None or not getattr(active, "id", None):
            raise ServiceValidationError("No active Alarm.com system on the selected account.")

        type_name = str(call.data[ATTR_PANIC_TYPE])
        ptid = panic_type_id(type_name)
        if ptid is None:
            raise ServiceValidationError(
                f"Unknown panic_type {type_name!r}. "
                "Use police, fire, medical, silent_police, silent_medical, silent_fire, or aux."
            )

        partition_key = call.data.get(ATTR_PARTITION_ID)
        if partition_key:
            if partition_key not in hub.api.partitions:
                raise ServiceValidationError("partition_id is not on the active Alarm.com system.")
            partition = hub.api.partitions[partition_key]
        else:
            try:
                partition = next(iter(hub.api.partitions))
            except StopIteration as err:
                raise ServiceValidationError("This Alarm.com account has no partitions.") from err

        try:
            partition_number = int(partition.attributes.partition_id)
        except (TypeError, ValueError) as err:
            raise ServiceValidationError("Could not read a numeric partition id from Alarm.com.") from err

        camera_session = AlarmCameraSession.from_alarm_bridge(
            hub.api,
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
        )
        client = MobileVideoClient(camera_session)
        await client.ensure_login()
        try:
            pcid = resolve_panic_class_id(
                client.panic_items,
                panic_type_id=ptid,
                panic_class_id=call.data.get(ATTR_PANIC_CLASS_ID),
            )
        except ValueError as err:
            raise ServiceValidationError(
                "Could not determine PanicClassId. "
                "Pass panic_class_id explicitly or confirm panic buttons exist in the mobile app."
            ) from err

        try:
            result = await client.start_panic(
                device_uuid=str(active.id),
                partition=partition_number,
                panic_class_id=pcid,
                panic_type_id=ptid,
            )
        except Exception as err:
            raise HomeAssistantError(
                "Alarm.com did not confirm the panic request. Check the portal before retrying."
            ) from err

        if not result.get("success"):
            raise HomeAssistantError(
                "Alarm.com rejected the panic request. Check account permissions and panic setup."
            )
        return {"success": True, "panic_id": result.get("panic_id", 0)}

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_TRIGGER_PANIC,
        handle,
        schema=SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

