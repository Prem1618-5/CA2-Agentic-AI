import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from mine_agent.config import Settings
from mine_agent.orchestrator import MineSystem
from mine_agent.simulator import generate_scenario


def make_settings(tmp_path, **kw) -> Settings:
    return Settings.from_env(db_path=str(tmp_path / "test.db"), llm_enabled=False, **kw)


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path)


@pytest.fixture
def system(settings):
    s = MineSystem(settings)
    yield s
    s.memory.close()


def scenario_end() -> datetime:
    return datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)


async def replay(system: MineSystem, batches, *, tick=True) -> None:
    """Feed batches through the event-driven pipeline in data time."""
    await system.start()
    try:
        for b in batches:
            ts = max(r.ts for r in b.readings)
            await system.ingest(b, "test", now=ts + timedelta(minutes=1))
            if tick:
                await system.tick(ts)
            await system.bus.drain()
    finally:
        await system.stop()


@pytest.fixture(scope="session")
def scenario_result(tmp_path_factory):
    """Run the full 7-day scenario once and share the resulting system state."""
    tmp = tmp_path_factory.mktemp("scenario")
    sysm = MineSystem(make_settings(tmp))
    batches = generate_scenario(sysm.site, scenario_end())
    asyncio.run(replay(sysm, batches))
    return sysm, batches
