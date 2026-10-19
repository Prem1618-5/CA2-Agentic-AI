"""Field-gateway client: sends HMAC-signed sensor batches to the agent API.

Store-and-forward: if the server is unreachable, batches are appended to a
local buffer file and re-sent (oldest first) on the next run, so data from an
underground gateway is never lost during a network outage.

    python scripts/gateway_client.py --url http://127.0.0.1:8000 --hours 168 \
        --gateway GW-01 --key dev-device-key-gw01-change-me
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mine_agent.config import Settings  # noqa: E402
from mine_agent.orchestrator import load_site  # noqa: E402
from mine_agent.security import sign_payload  # noqa: E402
from mine_agent.simulator import generate_scenario  # noqa: E402

BUFFER = Path("gateway_buffer.jsonl")


def send(client: httpx.Client, url: str, gateway: str, key: str, raw: bytes, attempts: int = 4) -> bool:
    for i in range(attempts):
        ts = str(int(time.time()))  # fresh timestamp + signature per attempt (replay protection)
        try:
            r = client.post(f"{url}/ingest", content=raw, headers={
                "Content-Type": "application/json", "X-Gateway-Id": gateway,
                "X-Timestamp": ts, "X-Signature": sign_payload(key, ts, raw)})
            if r.status_code == 202:
                return True
            if r.status_code < 500 and r.status_code != 429:
                print(f"rejected ({r.status_code}): {r.text[:200]}")
                return True  # permanent error: do not buffer forever
        except httpx.HTTPError as exc:
            print(f"network error: {exc!r}")
        time.sleep(min(8, 2 ** i))
    return False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--gateway", default="GW-01")
    ap.add_argument("--key", required=True)
    ap.add_argument("--hours", type=int, default=168)
    args = ap.parse_args()

    site = load_site(Settings().site_config_path)
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    pending = [line.encode() for line in BUFFER.read_text().splitlines()] if BUFFER.exists() else []
    pending += [b.model_dump_json().encode() for b in generate_scenario(site, end, hours=args.hours,
                                                                         gateway_id=args.gateway)]
    failed: list[bytes] = []
    with httpx.Client(timeout=10) as client:
        for raw in pending:
            if failed or not send(client, args.url, args.gateway, args.key, raw):
                failed.append(raw)  # keep order: once offline, buffer the rest
    BUFFER.write_text("".join(f.decode() + "\n" for f in failed))
    print(json.dumps({"sent": len(pending) - len(failed), "buffered": len(failed)}))


if __name__ == "__main__":
    main()
