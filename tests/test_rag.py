import pytest

from mine_agent.config import Settings
from mine_agent.rag import ProcedureRetriever, tokenize


@pytest.fixture(scope="module")
def rag():
    return ProcedureRetriever(Settings().knowledge_dir)


def test_tokenizer_stems_and_drops_stopwords():
    assert tokenize("The evacuations of the zones") == ["evacu", "zone"]


@pytest.mark.parametrize("query,level,expected", [
    ("level 3 trigger RED danger evacuate", "RED", "TARP_SUBSIDENCE §Level 3 Trigger - RED (Danger / Evacuate)"),
    ("level 1 trigger YELLOW watch", "YELLOW", "TARP_SUBSIDENCE §Level 1 Trigger - YELLOW (Watch)"),
    ("sirens muster head count", "RED", "EVACUATION_PROCEDURE §Evacuation Execution"),
    ("pore pressure dewatering", None, "GROUND_CONTROL_INSPECTION §Pore Pressure and Water"),
    ("instrument stopped reporting telemetry", "MAINT", "SENSOR_FAULT_PROCEDURE §Instrument Not Reporting"),
])
def test_retrieves_expected_procedure(rag, query, level, expected):
    hits = rag.search(query, level=level, top_k=1)
    assert hits and hits[0]["citation"] == expected
    assert hits[0]["actions"], "procedures must yield actionable steps"


def test_level_filter_excludes_other_levels(rag):
    hits = rag.search("evacuate personnel siren", level="YELLOW", top_k=10)
    assert all("YELLOW" in h["levels"] or not h["levels"] for h in hits)


def test_irrelevant_query_returns_nothing(rag):
    assert rag.search("cricket world cup score", top_k=3) == []


def test_synonyms_bridge_operator_vocabulary(rag):
    hits = rag.search("what to do about faulty sensor spikes", top_k=1)
    assert hits[0]["citation"] == "SENSOR_FAULT_PROCEDURE §Spikes and Outliers"
