from __future__ import annotations
from typing import Any
import asyncio
from datetime import timedelta
from collections.abc import Callable
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant import config_entries, core
from homeassistant.core import CoreState, callback
from homeassistant.const import EVENT_HOMEASSISTANT_START
from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import (
    ConfigType,
    DiscoveryInfoType
)
from homeassistant.const import (
    STATE_ON,
    STATE_OFF,
    STATE_HOME,
    STATE_NOT_HOME,
    STATE_UNKNOWN
)
from homeassistant.core import Event
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_track_state_change_event,
    async_track_time_interval,
)
import logging
from .const import (
    DOMAIN,
    OCCUPANCY_SENSOR,
    PRIORITY_OCCUPANCY_SENSOR,
    PRESENCE_SENSOR,
    CONF_PRIORITY,
    STATE_AWAY,
    CONF_NAME,
    ATTR_FRIENDLY_NAME,
    ATTR_GUESTS,
    ATTR_KNOWN_PEOPLE,
    ATTR_LAST_TO_ARRIVE,
    ATTR_LAST_TO_LEAVE,
    ATTR_WHO_IS_HOME,
    ATTR_PRIORITY_HOME,
    ATTR_PRIORITY_PEOPLE_HOME,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
        hass: core.HomeAssistant,
        config_entry: config_entries.ConfigEntry,
        async_add_entities,
) -> None:
    """Add sensors for passed config_entry in HA."""
    _LOGGER.debug("Setting up entry for Home Occupancy.")
    config = hass.data[DOMAIN][config_entry.entry_id]
    if config_entry.options:
        for key in [k for k in config if k.startswith("sensor_")]:
            del config[key]
        config.update(config_entry.options)

    # Initialize the binary_sensor with the configuration
    binary_sensors = [
        HomeOccupancyBinarySensor(hass, config),
        PriorityOccupancyBinarySensor(hass, config),
    ]
    async_add_entities(binary_sensors, update_before_add=True)


async def async_setup_platform(
        hass: HomeAssistant,
        config: ConfigType,
        async_add_entities: Callable,
        discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the sensor platform."""
    _LOGGER.debug("Setting up platform for Home Occupancy.")
    binary_sensors = [config[OCCUPANCY_SENSOR]]
    async_add_entities(binary_sensors, update_before_add=True)

class HomeOccupancyBinarySensor(BinarySensorEntity, RestoreEntity):
    """Occupancy Sensor."""

    _sensor_name = OCCUPANCY_SENSOR
    _friendly_name = "Home occupancy"

    def __init__(self, hass: core.HomeAssistant, config):
        _LOGGER.debug("Initializing %s for Home Occupancy.", type(self).__name__)
        super().__init__()
        self.attrs: dict[str, Any] = {ATTR_FRIENDLY_NAME: self._friendly_name}
        self._name = self._sensor_name
        self.entity_id = f"binary_sensor.{DOMAIN}_{self._name}"
        self._attr_device_class = BinarySensorDeviceClass.OCCUPANCY
        self._state = None
        self._available = True
        self._attr_unique_id = f"combined_{self._name}"
        self.config = config
        self.home_states: list[str] = [STATE_ON, STATE_HOME]
        self.away_states: list[str] = [STATE_OFF, STATE_NOT_HOME, STATE_AWAY]
        self.home_and_unknown_states: list[str] = self.home_states + [STATE_UNKNOWN]
        self.away_and_unknown_states: list[str] = self.away_states + [STATE_UNKNOWN]
        self.presence_sensors: list[str] = []
        self.counted_sensors: list[str] = []
        self.last_to_leave = None
        self.last_to_arrive = None


    async def update_away_states(self):
        """Update away states to include all zone names, excluding home states."""
        zone_entities = [state.entity_id for state in self.hass.states.async_all()
                         if state.entity_id.startswith("zone.") and state.entity_id != "zone.home"]
        zone_names = [self.hass.states.get(entity_id).state for entity_id in zone_entities]

        # Filter out any states that are considered home states
        zone_names = [name for name in zone_names if name not in self.home_states]

        self.away_states.extend(zone_names)
        self.away_states = list(set(self.away_states))  # Remove duplicates, if any

    async def async_added_to_hass(self):
        """Run when entity is added to hass."""

        @callback
        def _async_on_ha_start(_):
            self.hass.async_create_task(self.update_away_states())

        self.async_on_remove(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_START, _async_on_ha_start)
        )

        # Restore the last state if available
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self._state = last_state.state
            self.attrs.update(last_state.attributes)

        # Every configured sensor is listened to (so attributes such as guests stay
        # current); only counted_sensors decide this entity's on/off state.
        self.presence_sensors = [self.config[key][PRESENCE_SENSOR] for key in self.config if key.startswith("sensor_")]
        self.counted_sensors = [self.config[key][PRESENCE_SENSOR] for key in self._counted_keys()]

        # async_track_state_change was removed in HA 2025.5; the event-based
        # tracker fires on every change, so filter to arrive/leave transitions here.
        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                self.presence_sensors,
                self._async_presence_changed,
            )
        )

        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self.async_update,
                timedelta(minutes=10)
            )
        )

        # await asyncio.sleep(15)  # Delete once you have a better solution.
        # await self.async_update()
        if self.hass.state == CoreState.running:
            await self.async_update()
        else:
            @callback
            def _async_set_initial_state(_):
                self.hass.async_create_task(self.async_update())

            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_START, _async_set_initial_state)

        _LOGGER.debug(f"Presence sensors list: {self.presence_sensors}")

    def _counted_keys(self) -> list[str]:
        """Config keys of the sensors that decide this entity's state."""
        return [key for key in self.config if key.startswith("sensor_")]

    def _priority_keys(self) -> list[str]:
        """Config keys of the sensors flagged as priority people."""
        return [
            key for key in self.config
            if key.startswith("sensor_") and self.config[key].get(CONF_PRIORITY, False)
        ]

    @property
    def name(self) -> str:
        """Return the name of the entity."""
        return self._name

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the sensor."""
        return self._attr_unique_id

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self._available

    @property
    def is_on(self) -> bool | None:
        if self._state is None:
            return None
        return self._state == STATE_ON
    
    # @property
    # def state(self) -> str | None:
    #     return self._state

    # @property
    # def extra_state_attributes(self) -> dict[str, Any]:
    #     return self.attrs

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        return {
            'last_to_leave': self.last_to_leave,
            'last_to_arrive': self.last_to_arrive,
            **self.attrs  # Include other attributes already set in self.attrs
        }

    async def async_update_guests(self):
        # Retrieve guest sensor state
        guest_sensors = [val[PRESENCE_SENSOR] for val in self.config.values() if
                         isinstance(val, dict) and CONF_NAME in val and "guest" in val[CONF_NAME].lower()]
        guest_sensor_entity_id = guest_sensors[0] if guest_sensors else None
        return self.check_is_on(guest_sensor_entity_id) if guest_sensor_entity_id else None

    async def async_update_attributes(self):
        # Get current who is home
        new_attrs = self.who_is_home()
        # Update guests
        new_attrs[ATTR_GUESTS] = await self.async_update_guests()
        # Update last to arrive and leave based on tracked changes
        new_attrs[ATTR_LAST_TO_ARRIVE] = self.last_to_arrive
        new_attrs[ATTR_LAST_TO_LEAVE] = self.last_to_leave
        # Priority people (e.g. the adults), independent of this entity's own scope
        priority_home = [
            self.config[key][CONF_NAME] for key in self._priority_keys()
            if self.check_is_on(self.config[key][PRESENCE_SENSOR])
        ]
        new_attrs[ATTR_PRIORITY_HOME] = bool(priority_home)
        new_attrs[ATTR_PRIORITY_PEOPLE_HOME] = priority_home
        return new_attrs

    async def async_update(self, now=None) -> None:
        """Update binary_sensor"""
        new_attrs = await self.async_update_attributes()
        # Determine if anyone is home
        anyone_home = any(self.check_is_on(sensor) for sensor in self.counted_sensors)
        new_state = STATE_ON if anyone_home else STATE_OFF

        # Check for changes in attributes and state
        attributes_changed = any(self.attrs.get(attr) != new_attrs.get(attr) for attr in new_attrs)
        state_changed = self._state != new_state

        # Update state and attributes if there are changes
        if state_changed or attributes_changed:
            self._state = new_state
            self.attrs.update(new_attrs)
            self.async_write_ha_state()  # This will schedule an update to HA

    async def _async_presence_changed(self, event: Event[EventStateChangedData]) -> None:
        """Handle a presence sensor state change; act only on arrive/leave transitions."""
        entity_id = event.data["entity_id"]
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        if new_state is None:
            return
        old = old_state.state if old_state is not None else STATE_UNKNOWN
        arrived = old in self.away_and_unknown_states and new_state.state in self.home_states
        left = old in self.home_and_unknown_states and new_state.state in self.away_states
        if arrived or left:
            await self.async_track_home(entity_id, old_state, new_state)

    async def async_track_home(self, entity_id, old_state, new_state) -> None:
        """Track state changes of associated device_tracker, person, and binary_sensor entities"""
        if old_state == new_state:
            return
        # Retrieve the person's name associated with the entity_id from self.config
        person_name = next((config[CONF_NAME] for key, config in self.config.items()
                            if isinstance(config, dict) and PRESENCE_SENSOR in config and config[
                                PRESENCE_SENSOR] == entity_id), "unknown")

        # Assign last to arrive or leave based on state (only people this entity counts)
        if entity_id in self.counted_sensors:
            if new_state.state in self.home_states:
                self.last_to_arrive = person_name
            if new_state.state in self.away_states:
                self.last_to_leave = person_name

        # Update attributes
        new_attrs = await self.async_update_attributes()

        # Determine if anyone is home
        anyone_home = any(self.check_is_on(sensor) for sensor in self.counted_sensors)
        new_sensor_state = STATE_ON if anyone_home else STATE_OFF

        # Check for changes in attributes
        attributes_changed = any(self.attrs.get(attr) != new_attrs.get(attr) for attr in new_attrs)

        # Check if the state or any attributes have changed before updating
        if self._state != new_sensor_state or attributes_changed:
            self._state = new_sensor_state
            self.attrs.update(new_attrs)
            self.async_write_ha_state()

    def who_is_home(self) -> dict:
        """Determine who is home and return attributes."""
        who_is_home = []
        for key in self._counted_keys():
            val = self.config[key]
            state = self.hass.states.get(val[PRESENCE_SENSOR])
            if state and state.state.lower() == "home":
                who_is_home.append(val[CONF_NAME])

        # Construct the dictionary of attributes
        attributes = {
            ATTR_KNOWN_PEOPLE: str(len(who_is_home)),
            ATTR_WHO_IS_HOME: who_is_home,
            # Include other attributes like last_to_leave and last_to_arrive if needed
        }

        return attributes

    def check_is_on(self, entity_id) -> bool:
        """Check state of entity (Synchronous version)"""
        entity = self.hass.states.get(entity_id)
        if entity:
            is_home = entity.state in self.home_states
            return is_home
        return False


class PriorityOccupancyBinarySensor(HomeOccupancyBinarySensor):
    """Occupancy of the priority people only (e.g. the adults of the household).

    Off when no priority person is configured.
    """

    _sensor_name = PRIORITY_OCCUPANCY_SENSOR
    _friendly_name = "Priority occupancy"

    def _counted_keys(self) -> list[str]:
        return self._priority_keys()

    @property
    def name(self) -> str:
        return self._friendly_name
