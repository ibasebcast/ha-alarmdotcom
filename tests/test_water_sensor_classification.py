"""Water issue status must not be presented as a detected leak."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass

from custom_components.alarmdotcom import binary_sensor
from custom_components.alarmdotcom._pyalarmdotcomajax.models.jsonapi import Resource

pyadc = binary_sensor.pyadc
WaterSensorController = pyadc.WaterSensorController
EventWSMessage = pyadc.websocket.messages.EventWSMessage
ResourceEventType = pyadc.websocket.messages.ResourceEventType


def _water_sensor(state):
    return pyadc.water_sensor.WaterSensor(api_resource=Resource.from_dict({
        "id": "synthetic-water", "type": "devices/water-sensor",
        "attributes": {
            "batteryLevelNull": None, "batteryLevelClassification": None,
            "canBeSaved": False, "canConfirmStateChange": False,
            "canReceiveCommands": False, "hasPermissionToChangeState": False,
            "remoteCommandsEnabled": False, "state": state,
            "description": "Synthetic water sensor",
        },
    }))


@pytest.mark.parametrize(("state", "device_class", "is_on"), [
    (10, BinarySensorDeviceClass.PROBLEM, True),
    (11, BinarySensorDeviceClass.PROBLEM, False),
    (5, BinarySensorDeviceClass.MOISTURE, False),
    (6, BinarySensorDeviceClass.MOISTURE, True),
    (0, BinarySensorDeviceClass.MOISTURE, None),
    (1, BinarySensorDeviceClass.MOISTURE, False),
    (2, BinarySensorDeviceClass.MOISTURE, True),
])
def test_water_sensor_class_uses_explicit_status_semantics(state, device_class, is_on):
    """Decode real resources while preserving ordinary leak and unknown states."""
    resource = _water_sensor(state)
    hub = SimpleNamespace(api=SimpleNamespace(sensors={}, water_sensors={resource.id: resource}))
    assert binary_sensor.device_class_fn(hub, resource.id) == device_class
    assert binary_sensor.is_on_fn(hub, resource.id) is is_on


@pytest.mark.parametrize(("initial", "opened", "expected"), [
    (10, True, 10), (10, False, 11), (11, True, 10), (11, False, 11),
    (5, True, 2), (5, False, 1), (6, True, 2), (6, False, 1),
])
async def test_issue_status_survives_generic_water_events(initial, opened, expected):
    """An issue sensor must not become a moisture sensor after a live update."""
    resource = _water_sensor(initial)
    message = MagicMock(spec=EventWSMessage)
    message.subtype = ResourceEventType.Opened if opened else ResourceEventType.Closed
    # The universal handler writes its generic OPEN/CLOSED before this override.
    resource.api_resource.attributes["state"] = 2 if opened else 1
    resource.api_resource.attributes["desiredState"] = 2 if opened else 1
    await WaterSensorController._handle_event(MagicMock(), resource, message)
    assert resource.api_resource.attributes["state"] == expected
    assert resource.api_resource.attributes["desiredState"] == expected


def test_resource_refresh_updates_the_entity_classification():
    """A startup unknown must not permanently freeze the moisture device class."""
    resource = _water_sensor(0)
    hub = SimpleNamespace(api=SimpleNamespace(sensors={}, water_sensors={resource.id: resource}))
    entity = object.__new__(binary_sensor.AdcBinarySensorEntity)
    entity.hub = hub
    entity.resource_id = resource.id
    entity.entity_description = binary_sensor.ENTITY_DESCRIPTIONS[0]
    message = pyadc.ResourceEventMessage(topic=pyadc.EventBrokerTopic.RESOURCE_UPDATED, id=resource.id)
    for state, expected in [(0, BinarySensorDeviceClass.MOISTURE), (10, BinarySensorDeviceClass.PROBLEM),
                            (11, BinarySensorDeviceClass.PROBLEM), (5, BinarySensorDeviceClass.MOISTURE)]:
        resource.attributes.state = pyadc.sensor.SensorState(state)
        entity.update_state(message)
        assert entity.device_class == expected
        assert entity.is_on is (True if state == 10 else None if state == 0 else False)
