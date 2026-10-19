"""LLM integration tests with a fake Anthropic client (no network, no key)."""
import asyncio
from types import SimpleNamespace as NS

from mine_agent.assistant import OperatorAssistant
from mine_agent.llm import AlertNarrator, validate_narrative
from mine_agent.monitoring import Metrics
from mine_agent.orchestrator import MineSystem

CTX = {"alert_id": "AL-1", "level": "RED", "zone_id": "PANEL-B", "zone_name": "Panel B", "score": 85.0,
       "confidence": 1.0, "reasons": ["SET-B1 4.20 /day"], "flags": [], "exposed_assets": [],
       "actions": ["Evacuate all personnel"], "citations": ["TARP §Level 3"]}


class FakeMessages:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []

    async def create(self, **kw):
        self.requests.append(kw)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def fake_client(*responses):
    return NS(beta=NS(messages=FakeMessages(responses)))


def text_response(text, stop="end_turn"):
    return NS(stop_reason=stop, content=[NS(type="text", text=text)])


def test_narrator_uses_validated_llm_text(settings):
    client = fake_client(text_response("[RED] PANEL-B: evacuate now. Score 85. 1) Evacuate all personnel. Ack AL-1."))
    n = AlertNarrator(settings, Metrics(), client=client)
    text, source = asyncio.run(n.narrate(CTX))
    assert source == "llm" and text.startswith("[RED] PANEL-B")
    req = client.beta.messages.requests[0]
    assert req["model"] == settings.llm_model and req["fallbacks"] == "default"
    assert "thinking" not in req and "temperature" not in req


def test_narrator_rejects_hallucinated_numbers_and_errors(settings):
    for resp in (text_response("[RED] PANEL-B evacuate 5000 people within 12 minutes"),  # invented numbers
                 text_response("Everything is fine"),                                     # missing level/zone
                 text_response("", stop="refusal"),
                 RuntimeError("API down")):
        n = AlertNarrator(settings, Metrics(), client=fake_client(resp))
        text, source = asyncio.run(n.narrate(CTX))
        assert source == "template" and text.startswith("[RED] PANEL-B")


def test_validate_narrative_rules():
    assert validate_narrative("[RED] PANEL-B score 85", CTX)
    assert not validate_narrative("[RED] PANEL-B score 99", CTX)
    assert not validate_narrative("x" * 2000, CTX)


def test_assistant_tool_loop_with_allow_list(settings):
    system = MineSystem(settings)
    tool_turn = NS(stop_reason="tool_use", content=[
        NS(type="tool_use", id="t1", name="zone_status", input={"zone_id": "PANEL-B"}),
        NS(type="tool_use", id="t2", name="ts_clean", input={}),  # not allow-listed
        NS(type="tool_use", id="t3", name="search_procedures", input={"query": "x"}),  # invalid (too short)
    ])
    client = fake_client(tool_turn, text_response("PANEL-B is UNKNOWN; no assessment yet."))
    a = OperatorAssistant(settings, system.tools, Metrics(), client=client)
    out = asyncio.run(a.ask("status of PANEL-B?"))
    assert out["mode"] == "llm" and "PANEL-B" in out["answer"]
    results = client.beta.messages.requests[1]["messages"][2]["content"]  # user turn with tool results
    assert [r["is_error"] for r in results] == [False, True, True]
    assert client.beta.messages.requests[0]["tools"][0]["name"] == "zone_status"
    system.memory.close()


def test_assistant_falls_back_to_rules_when_llm_fails(settings):
    system = MineSystem(settings)
    a = OperatorAssistant(settings, system.tools, Metrics(), client=fake_client(RuntimeError("timeout")))
    out = asyncio.run(a.ask("What procedure for pore pressure rise?"))
    assert out["mode"] == "rules" and "GROUND_CONTROL_INSPECTION" in out["answer"]
    system.memory.close()


def test_rules_assistant_uses_zone_level_and_word_boundaries(settings):
    import re
    from mine_agent.assistant import OperatorAssistant as OA
    system = MineSystem(settings)
    a = OA(settings, system.tools, Metrics(), client=None)
    out = asyncio.run(a.ask("Which actions are required for sensor faults?"))  # "required" must not mean RED
    proc = [c for c in out["tool_calls"] if c["tool"] == "search_procedures"][0]
    assert proc["args"]["level"] is None
    assert re.search(r"SENSOR_FAULT_PROCEDURE", out["answer"])
    system.memory.close()
