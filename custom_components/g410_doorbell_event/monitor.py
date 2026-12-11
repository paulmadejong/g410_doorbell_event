"""Matter node monitoring and auto-discovery logic."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.components.matter.helpers import get_matter
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from matter_server.common.models import EventType, MatterNodeEvent

from .const import (
    DOMAIN,
    ENTITY_RING,
    EVENT_DOORBELL,
    EVENT_RING,
    OCCUPANCY_SENSING_CLUSTER_ID,
)
from .discovery import (
    extract_occupied_flag,
    iter_candidates,
    resolve_candidate,
    summarize_candidate,
)
from .models import DoorbellListener, MonitorState

_LOGGER = logging.getLogger(__name__)


class DoorbellMonitor:
    """Manage Matter subscriptions and a single resolved endpoint."""

    hass: HomeAssistant
    matter_client: Any
    state: MonitorState

    def __init__(
        self,
        hass: HomeAssistant,
        event_store: Store[dict[str, int]],
        preferred_node_id: int | None = None,
        preferred_endpoint_id: int | None = None,
    ) -> None:
        self.hass = hass
        self._event_store = event_store
        self._event_numbers: dict[str, int] = {}
        self._event_numbers_loaded = False
        self.matter_client = get_matter(hass).matter_client
        self.preferred_node_id = preferred_node_id
        self.preferred_endpoint_id = preferred_endpoint_id
        self.state = MonitorState()
        self._listeners: list[DoorbellListener] = []
        self._unsubscribers: list[Callable[[], None]] = []
        self._rescan_lock = asyncio.Lock()

    async def async_start(self) -> None:
        """Set up subscriptions and resolve the active endpoint."""

        try:
            self._event_numbers = await self._event_store.async_load() or {}
            self._event_numbers_loaded = True
            self._unsubscribers.append(
                self.matter_client.subscribe_events(self._handle_node_event, EventType.NODE_EVENT)
            )
            for event_type in (
                EventType.NODE_ADDED,
                EventType.NODE_UPDATED,
                EventType.NODE_REMOVED,
                EventType.ENDPOINT_ADDED,
                EventType.ENDPOINT_REMOVED,
            ):
                self._unsubscribers.append(
                    self.matter_client.subscribe_events(self._handle_topology_event, event_type)
                )

            await self.async_rescan("startup")
        except BaseException:
            await self.async_stop()
            raise

    async def async_stop(self) -> None:
        """Tear down all subscriptions."""

        while self._unsubscribers:
            unsubscribe = self._unsubscribers.pop()
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Failed to unsubscribe Matter listener")
        self._listeners.clear()
        if self._event_numbers_loaded:
            try:
                await self._event_store.async_save(self._event_numbers)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Failed to persist Matter event numbers during shutdown")

    def _event_number_key(self, node_id: int) -> str:
        """Return a fabric-scoped identity for a Matter node."""

        server_info = getattr(self.matter_client, "server_info", None)
        fabric_id = getattr(server_info, "compressed_fabric_id", None)
        if fabric_id is None:
            return f"node:{node_id}"
        return f"fabric:{fabric_id:016X}:node:{node_id}"

    def _accept_event_number(self, data: MatterNodeEvent) -> bool:
        """Remember a new node event number and reject replays or out-of-order events."""

        event_number = getattr(data, "event_number", None)
        if not isinstance(event_number, int) or isinstance(event_number, bool):
            return True
        if event_number < 0 or event_number >= 2**64:
            _LOGGER.debug(
                "Ignoring invalid Matter event number=%s for node=%s",
                event_number,
                data.node_id,
            )
            return False

        key = self._event_number_key(data.node_id)
        previous = self._event_numbers.get(key)
        if previous is not None and event_number <= previous:
            _LOGGER.debug(
                "Ignoring duplicate or out-of-order Matter event for node=%s: "
                "event_number=%s last_accepted=%s",
                data.node_id,
                event_number,
                previous,
            )
            return False

        self._event_numbers[key] = event_number
        self._schedule_event_number_save()
        return True

    def _schedule_event_number_save(self) -> None:
        """Schedule a non-blocking save of the latest Matter event numbers."""

        self._event_store.async_delay_save(lambda: dict(self._event_numbers), 0)

    def async_add_ring_listener(self, listener: DoorbellListener) -> Callable[[], None]:
        """Register a callback for ring events."""

        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    async def async_rescan(self, reason: str) -> None:
        """Re-evaluate the node inventory and pick an active endpoint if possible."""

        async with self._rescan_lock:
            candidates = iter_candidates(self.matter_client)
            status, candidate, ranked = resolve_candidate(
                candidates,
                preferred_node_id=self.preferred_node_id,
                preferred_endpoint_id=self.preferred_endpoint_id,
            )

            if status == "missing":
                self.state.candidate = None
                self.state.status = "missing"
                self.state.detail = (
                    "No available Matter node with Occupancy Sensing support was found."
                )
                self.state.last_occupied = None
                _LOGGER.warning("%s", self.state.detail)
                return

            if status == "invalid_override":
                self.state.candidate = None
                self.state.status = "invalid_override"
                self.state.detail = (
                    "Configured node/endpoint override does not match any available "
                    "Occupancy Sensing endpoint."
                )
                self.state.last_occupied = None
                _LOGGER.error(
                    "%s Candidates: %s",
                    self.state.detail,
                    "; ".join(summarize_candidate(item) for item in ranked),
                )
                return

            if status == "ambiguous" or candidate is None:
                self.state.candidate = None
                self.state.status = "ambiguous"
                self.state.detail = (
                    "Multiple Occupancy Sensing endpoints matched; "
                    "manual endpoint selection is required."
                )
                self.state.last_occupied = None
                _LOGGER.error(
                    "%s Candidates: %s",
                    self.state.detail,
                    "; ".join(summarize_candidate(item) for item in ranked),
                )
                return

            previous = self.state.candidate
            self.state.candidate = candidate
            self.state.status = "ready"
            self.state.detail = summarize_candidate(candidate)

            if previous != candidate:
                self.state.last_occupied = None
                _LOGGER.info(
                    "Resolved Aqara G410 Matter endpoint after %s: %s",
                    reason,
                    self.state.detail,
                )
            else:
                _LOGGER.debug(
                    "Aqara G410 Matter endpoint unchanged after %s: %s",
                    reason,
                    self.state.detail,
                )

    def _handle_topology_event(self, event: EventType, data: Any) -> None:
        """Rescan when the Matter topology changes."""

        if event == EventType.NODE_REMOVED:
            node_id = data if isinstance(data, int) and not isinstance(data, bool) else None
            if node_id is None:
                node_id = getattr(data, "node_id", None)
            if isinstance(node_id, int) and not isinstance(node_id, bool):
                key = self._event_number_key(node_id)
                if self._event_numbers.pop(key, None) is not None:
                    _LOGGER.debug(
                        "Cleared stored Matter event number for removed node=%s",
                        node_id,
                    )
                    self._schedule_event_number_save()
        self.hass.async_create_task(self.async_rescan("topology update"))

    def _handle_node_event(self, event: EventType, data: MatterNodeEvent) -> None:
        """Fire a Home Assistant event when the selected endpoint reports occupied=true."""

        del event
        candidate = self.state.candidate
        _LOGGER.debug(
            "Received Matter node event: status=%s candidate=%s data_node=%s data_endpoint=%s "
            "data_cluster=%s payload=%s",
            self.state.status,
            summarize_candidate(candidate) if candidate is not None else None,
            getattr(data, "node_id", None),
            getattr(data, "endpoint_id", None),
            getattr(data, "cluster_id", None),
            getattr(data, "data", None),
        )
        if candidate is None or self.state.status != "ready":
            _LOGGER.debug(
                "Ignoring Matter node event because monitor is not ready: status=%s candidate=%s",
                self.state.status,
                summarize_candidate(candidate) if candidate is not None else None,
            )
            return

        if data.node_id != candidate.node_id or data.endpoint_id != candidate.endpoint_id:
            _LOGGER.debug(
                "Ignoring Matter node event due to node/endpoint mismatch: expected node=%s "
                "endpoint=%s, got node=%s endpoint=%s",
                candidate.node_id,
                candidate.endpoint_id,
                data.node_id,
                data.endpoint_id,
            )
            return

        if data.cluster_id != OCCUPANCY_SENSING_CLUSTER_ID:
            _LOGGER.debug(
                "Ignoring Matter node event due to cluster mismatch: expected=%s got=%s",
                OCCUPANCY_SENSING_CLUSTER_ID,
                data.cluster_id,
            )
            return

        if not self._accept_event_number(data):
            return

        payload = data.data or {}
        occupied = extract_occupied_flag(payload)

        if occupied is not True:
            self.state.last_occupied = False
            _LOGGER.debug(
                "Ignoring occupancy event without occupied=true for node=%s endpoint=%s "
                "payload=%s extracted_occupied=%s",
                data.node_id,
                data.endpoint_id,
                payload,
                occupied,
            )
            return

        if self.state.last_occupied is None:
            self.state.last_occupied = True
        elif self.state.last_occupied is True:
            _LOGGER.debug(
                "Ignoring repeated occupied=true event for node=%s endpoint=%s payload=%s",
                data.node_id,
                data.endpoint_id,
                payload,
            )
            return

        self.state.last_occupied = True

        _LOGGER.info(
            "Doorbell event detected on node=%s endpoint=%s event_id=%s event_number=%s",
            data.node_id,
            data.endpoint_id,
            getattr(data, "event_id", None),
            getattr(data, "event_number", None),
        )
        event_payload = {
            "domain": DOMAIN,
            "node_id": data.node_id,
            "endpoint_id": data.endpoint_id,
            "cluster_id": data.cluster_id,
            "event_id": getattr(data, "event_id", None),
            "event_number": getattr(data, "event_number", None),
            "priority": getattr(data, "priority", None),
            "timestamp": getattr(data, "timestamp", None),
            "timestamp_type": getattr(data, "timestamp_type", None),
            "occupied": True,
            "event_type": ENTITY_RING,
            "raw_data": payload,
        }

        for listener in tuple(self._listeners):
            try:
                listener(event_payload)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Ring listener callback failed")

        self.hass.bus.async_fire(EVENT_DOORBELL, event_payload)
        self.hass.bus.async_fire(EVENT_RING, event_payload)
        _LOGGER.info(
            "Fired legacy bus events: %s and %s",
            EVENT_DOORBELL,
            EVENT_RING,
        )
