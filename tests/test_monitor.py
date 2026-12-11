"""Monitor behavior tests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from matter_server.common.models import EventType

from custom_components.g410_doorbell_event.models import DoorbellCandidate, MonitorState
from custom_components.g410_doorbell_event.monitor import DoorbellMonitor


@dataclass
class FakeBus:
    """Capture fired Home Assistant bus events."""

    events: list[tuple[str, dict]]

    def async_fire(self, event_type: str, event_data: dict) -> None:
        self.events.append((event_type, event_data))


class FakeStore:
    """Keep storage data between monitor instances."""

    def __init__(self, data: dict[str, int] | None = None) -> None:
        self.data = data

    async def async_load(self) -> dict[str, int] | None:
        return self.data

    async def async_save(self, data: dict[str, int]) -> None:
        self.data = dict(data)

    def async_delay_save(self, data_func, _delay: float) -> None:
        self.data = data_func()


def _make_monitor() -> tuple[DoorbellMonitor, list[tuple[str, dict]]]:
    """Create a monitor instance without constructing full Matter runtime."""

    bus_events: list[tuple[str, dict]] = []
    monitor = DoorbellMonitor.__new__(DoorbellMonitor)
    monitor.hass = SimpleNamespace(bus=FakeBus(bus_events), async_create_task=lambda coro: coro)
    monitor.matter_client = SimpleNamespace(server_info=None)
    monitor._event_store = FakeStore()
    monitor._event_numbers = {}
    monitor._event_numbers_loaded = True
    monitor.state = MonitorState(
        candidate=DoorbellCandidate(
            node_id=3,
            endpoint_id=2,
            node_name="G410",
            endpoint_name="Doorbell",
            score=100,
            reasons=("occupancy sensing cluster present",),
        ),
        status="ready",
        detail="test",
    )
    monitor._listeners = []
    monitor._unsubscribers = []
    return monitor, bus_events


def _event(event_number: int, timestamp: int) -> SimpleNamespace:
    """Build a Matter occupancy event for node 3."""

    return SimpleNamespace(
        node_id=3,
        endpoint_id=2,
        cluster_id=0x0406,
        data={"occupancy": {"occupied": True}},
        event_id=0,
        event_number=event_number,
        priority=3,
        timestamp=timestamp,
        timestamp_type=2,
    )


def test_monitor_ignores_duplicate_event_number_with_new_timestamp() -> None:
    """The Matter event number detects a replay even if its timestamp changes."""

    monitor, bus_events = _make_monitor()
    listener_calls: list[dict] = []
    monitor.async_add_ring_listener(listener_calls.append)

    monitor._handle_node_event("node_event", _event(1769474, 418198))
    monitor._handle_node_event("node_event", _event(1769474, 1796971664690))

    assert len(listener_calls) == 1
    assert len(bus_events) == 2


def test_monitor_persists_event_number_across_restart_and_accepts_next_event() -> None:
    """A restored watermark blocks a replay without delaying the next doorbell."""

    persisted = {"node:3": 1769474}
    monitor, bus_events = _make_monitor()
    monitor._event_store = FakeStore(persisted)
    listener_calls: list[dict] = []
    monitor.async_add_ring_listener(listener_calls.append)

    def subscribe(_listener, _event_type):
        assert monitor._event_numbers == persisted
        return lambda: None

    monitor.matter_client.subscribe_events = subscribe
    monitor.async_rescan = AsyncMock()
    asyncio.run(monitor.async_start())

    monitor._handle_node_event("node_event", _event(1769474, 1796971664690))
    monitor._handle_node_event("node_event", _event(1769475, 1796971665000))

    assert len(listener_calls) == 1
    assert listener_calls[0]["event_number"] == 1769475
    assert len(bus_events) == 2
    assert monitor._event_store.data == {"node:3": 1769475}
    asyncio.run(monitor.async_stop())


def test_event_number_watermarks_are_scoped_by_fabric_and_node() -> None:
    """Different Matter nodes keep independent event-number watermarks."""

    monitor, _ = _make_monitor()
    monitor.matter_client.server_info = SimpleNamespace(compressed_fabric_id=0x1234)

    assert monitor._accept_event_number(_event(10, 1))
    other_node = _event(4, 1)
    other_node.node_id = 4
    assert monitor._accept_event_number(other_node)
    assert monitor._event_numbers == {
        "fabric:0000000000001234:node:3": 10,
        "fabric:0000000000001234:node:4": 4,
    }


def test_monitor_ignores_lower_event_number_as_out_of_order() -> None:
    """Lower event numbers are stale under Matter's per-node monotonicity rule."""

    monitor, bus_events = _make_monitor()
    monitor._event_numbers["node:3"] = 20
    listener_calls: list[dict] = []
    monitor.async_add_ring_listener(listener_calls.append)

    monitor._handle_node_event("node_event", _event(19, 2))

    assert listener_calls == []
    assert bus_events == []


def test_removed_node_can_be_recommissioned_with_lower_event_number() -> None:
    """A Matter node removal marks a new commissioning as a new event sequence."""

    monitor, _ = _make_monitor()
    monitor._event_numbers["node:3"] = 20
    monitor.hass.async_create_task = lambda coro: coro.close()

    monitor._handle_topology_event(EventType.NODE_REMOVED, 3)

    assert monitor._accept_event_number(_event(1, 2))
    assert monitor._event_numbers == {"node:3": 1}


def test_monitor_processes_new_event_immediately_after_startup() -> None:
    """A new physical ring is not delayed after startup."""

    monitor, bus_events = _make_monitor()
    listener_calls: list[dict] = []
    monitor.async_add_ring_listener(listener_calls.append)

    monitor._handle_node_event("node_event", _event(2, 4))

    assert len(listener_calls) == 1
    assert [event[0] for event in bus_events] == ["g410_doorbell_event", "aqara_g410_ring"]


def test_monitor_allows_first_true_after_startup_window() -> None:
    """A first occupied=true later on should still create a ring event."""

    monitor, bus_events = _make_monitor()
    listener_calls: list[dict] = []
    monitor.async_add_ring_listener(listener_calls.append)

    true_data = SimpleNamespace(
        node_id=3,
        endpoint_id=2,
        cluster_id=0x0406,
        data={"occupancy": {"occupied": True}},
        event_id=3,
        event_number=4,
        priority=3,
        timestamp=6,
        timestamp_type="system",
    )

    monitor._handle_node_event("node_event", true_data)

    assert len(listener_calls) == 1
    assert [event[0] for event in bus_events] == ["g410_doorbell_event", "aqara_g410_ring"]
    assert bus_events[0][1]["raw_data"] == {"occupancy": {"occupied": True}}


def test_monitor_allows_false_to_true_transition() -> None:
    """A later false->true transition should emit a ring event once."""

    monitor, bus_events = _make_monitor()
    listener_calls: list[dict] = []
    monitor.async_add_ring_listener(listener_calls.append)

    false_data = SimpleNamespace(
        node_id=3,
        endpoint_id=2,
        cluster_id=0x0406,
        data={"occupancy": {"occupied": False}},
        event_id=2,
        event_number=3,
        priority=3,
        timestamp=5,
        timestamp_type="system",
    )
    true_data = SimpleNamespace(
        node_id=3,
        endpoint_id=2,
        cluster_id=0x0406,
        data={"occupancy": {"occupied": True}},
        event_id=3,
        event_number=4,
        priority=3,
        timestamp=6,
        timestamp_type="system",
    )

    monitor._handle_node_event("node_event", false_data)
    monitor._handle_node_event("node_event", true_data)

    assert len(listener_calls) == 1
    assert listener_calls[0]["event_type"] == "ring"
    assert [event[0] for event in bus_events] == ["g410_doorbell_event", "aqara_g410_ring"]
    assert bus_events[0][1]["raw_data"] == {"occupancy": {"occupied": True}}


def test_monitor_ignores_non_occupied_event() -> None:
    """occupied=false must not emit a ring event."""

    monitor, bus_events = _make_monitor()
    listener_calls: list[dict] = []
    monitor.async_add_ring_listener(listener_calls.append)

    data = SimpleNamespace(
        node_id=3,
        endpoint_id=2,
        cluster_id=0x0406,
        data={"occupancy": {"occupied": False}},
        event_id=1,
        event_number=2,
        priority=3,
        timestamp=4,
        timestamp_type="system",
    )

    monitor._handle_node_event("node_event", data)

    assert listener_calls == []
    assert bus_events == []


def test_monitor_ignores_repeated_true_without_new_false_transition() -> None:
    """Repeated occupied=true events should not create duplicate rings."""

    monitor, bus_events = _make_monitor()
    listener_calls: list[dict] = []
    monitor.async_add_ring_listener(listener_calls.append)

    false_data = SimpleNamespace(
        node_id=3,
        endpoint_id=2,
        cluster_id=0x0406,
        data={"occupancy": {"occupied": False}},
        event_id=1,
        event_number=2,
        priority=3,
        timestamp=4,
        timestamp_type="system",
    )
    true_data = SimpleNamespace(
        node_id=3,
        endpoint_id=2,
        cluster_id=0x0406,
        data={"occupancy": {"occupied": True}},
        event_id=2,
        event_number=3,
        priority=3,
        timestamp=5,
        timestamp_type="system",
    )

    monitor._handle_node_event("node_event", false_data)
    monitor._handle_node_event("node_event", true_data)
    monitor._handle_node_event("node_event", true_data)

    assert len(listener_calls) == 1
    assert len(bus_events) == 2



def test_monitor_cleans_up_partial_subscriptions_when_start_fails() -> None:
    """Subscriptions created before a startup failure should be removed."""

    monitor, _ = _make_monitor()
    registered_events: list[EventType] = []
    unsubscribed_events: list[EventType] = []

    def subscribe_events(_listener, event_type):
        if event_type == EventType.NODE_UPDATED:
            raise RuntimeError("Matter subscription failed")
        registered_events.append(event_type)

        def unsubscribe() -> None:
            unsubscribed_events.append(event_type)

        return unsubscribe

    monitor.matter_client.subscribe_events = subscribe_events

    with pytest.raises(RuntimeError, match="Matter subscription failed"):
        asyncio.run(monitor.async_start())

    assert registered_events == [EventType.NODE_EVENT, EventType.NODE_ADDED]
    assert unsubscribed_events == [EventType.NODE_ADDED, EventType.NODE_EVENT]
    assert monitor._unsubscribers == []
