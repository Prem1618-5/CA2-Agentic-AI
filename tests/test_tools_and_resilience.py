import asyncio

import pytest

from mine_agent.events import Event, EventBus
from mine_agent.monitoring import Metrics
from mine_agent.notify import Dispatcher
from mine_agent.resilience import BreakerState, CircuitBreaker, CircuitOpenError, retry_async
from mine_agent.tools import build_registry
from mine_agent.tools.registry import Tool, ToolError, ToolValidationError, TransientToolError
from mine_agent.tools.timeseries import KinematicsInput


def run(coro):
    return asyncio.run(coro)


def test_registry_validates_arguments():
    reg = build_registry(Metrics())
    with pytest.raises(ToolValidationError):
        run(reg.call("ts_kinematics", {"t_days": [1, 2], "values": [1]}, caller="test"))
    assert reg.audit[-1]["outcome"] == "invalid"


def test_registry_unknown_tool():
    with pytest.raises(ToolError):
        run(build_registry(Metrics()).call("rm_rf", {}, caller="test"))


def test_registry_exports_anthropic_schemas():
    tools = build_registry(Metrics()).anthropic_tools(["ts_kinematics", "geo_cluster"])
    assert tools[0]["name"] == "ts_kinematics"
    assert tools[0]["input_schema"]["type"] == "object"
    assert "t_days" in tools[0]["input_schema"]["properties"]
    for t in tools:  # Claude tool-name rule
        assert t["name"].replace("_", "").isalnum()


def test_registry_retries_transient_and_times_out():
    m = Metrics()
    reg = build_registry(m)
    calls = {"n": 0}

    async def flaky(_):
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientToolError("blip")
        return "ok"

    async def slow(_):
        await asyncio.sleep(1)

    reg.register(Tool("flaky", "", KinematicsInput, flaky, attempts=3))
    reg.register(Tool("slow", "", KinematicsInput, slow, timeout_s=0.05))
    args = {"t_days": [0, 1, 2], "values": [0, 1, 2]}
    assert run(reg.call("flaky", args, caller="t")) == "ok" and calls["n"] == 3
    with pytest.raises(ToolError, match="timed out"):
        run(reg.call("slow", args, caller="t"))


def test_retry_gives_up():
    n = {"c": 0}

    async def boom():
        n["c"] += 1
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        run(retry_async(boom, attempts=3, base_delay=0))
    assert n["c"] == 3


def test_circuit_breaker_open_half_open_close():
    now = {"t": 0.0}
    cb = CircuitBreaker("x", failure_threshold=2, reset_timeout=10, clock=lambda: now["t"])

    async def fail():
        raise RuntimeError

    async def ok():
        return 1

    for _ in range(2):
        with pytest.raises(RuntimeError):
            run(cb.call(fail))
    assert cb.state is BreakerState.OPEN
    with pytest.raises(CircuitOpenError):
        run(cb.call(ok))
    now["t"] = 11
    assert cb.state is BreakerState.HALF_OPEN
    assert run(cb.call(ok)) == 1 and cb.state is BreakerState.CLOSED


def test_event_bus_retries_then_dead_letters_and_replays():
    async def scenario():
        bus = EventBus(Metrics(), handler_attempts=2, base_delay=0)
        state = {"fail": True, "seen": []}

        async def handler(e):
            if state["fail"]:
                raise RuntimeError("downstream down")
            state["seen"].append(e.payload["n"])

        bus.subscribe("t", handler, "h")
        await bus.start()
        await bus.publish(Event("t", {"n": 1}))
        await bus.drain()
        assert len(bus.dead_letters) == 1
        state["fail"] = False
        res = await bus.replay_dead_letters()
        await bus.stop()
        return res, state["seen"], bus

    res, seen, bus = run(scenario())
    assert res == {"replayed": 1, "recovered": 1, "remaining": 0}
    assert seen == [1] and not bus.dead_letters


def test_event_bus_propagates_correlation_id():
    async def scenario():
        bus = EventBus(Metrics())
        seen = []

        async def first(e):
            await bus.publish(e.child("second", {}, "first"))

        async def second(e):
            seen.append(e.correlation_id)

        bus.subscribe("first", first, "a")
        bus.subscribe("second", second, "b")
        await bus.start()
        root = Event("first", {})
        await bus.publish(root)
        await bus.drain()
        await bus.stop()
        return root.correlation_id, seen

    cid, seen = run(scenario())
    assert seen == [cid]


def test_dispatcher_fails_over_when_sms_down(settings):
    d = Dispatcher(settings, Metrics())
    d.channels["sms"].forced_down = True
    delivery = run(d.deliver("sms", "mine_manager", "test"))
    assert delivery.ok and delivery.via == "voice" and delivery.attempts >= 4
    assert d.breakers["sms"].state is BreakerState.OPEN
    # with the breaker open, the next message skips SMS immediately
    delivery2 = run(d.deliver("sms", "mine_manager", "test2"))
    assert delivery2.ok and delivery2.via == "voice"
