"""#749: Core's own client sends what OpenClaw's sends, frame for frame. OpenClaw's own is run for it against the fake
gateway: no gateway starts, and it needs no model and no network. After an OpenClaw bump it shows what changed."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from fakegateway import TOKEN, FakeGateway
from klepa_core.host.gatewaycall import SCOPES, Gateway, call
from klepa_core.host.runtime import Runtime

RUNTIME = os.environ.get("KLEPA_TEST_RUNTIME")
pytestmark = pytest.mark.skipif(not RUNTIME, reason="needs KLEPA_TEST_RUNTIME: an installed host runtime")
PARAMS = {
    "channels.status": {"channel": "telegram"},
    "channels.start": {"channel": "telegram"},
    "channels.stop": {"channel": "telegram"},
    "usage.status": {},
    "sessions.list": {"limit": 100, "offset": 0},
    "memory.search": {"query": "passport", "agentId": "m1"},
    "sessions.delete": {"key": "agent:m1:telegram:direct:1", "deleteTranscript": True},
    "sessions.reset": {"key": "agent:m1:telegram:direct:1", "reason": "reset"},
    "agent": {
        "message": "a question", "sessionKey": "agent:m1:telegram:direct:1", "deliver": True, "channel": "telegram",
        "to": "1", "threadId": "7", "idempotencyKey": "replay-1",
    },
}  # fmt: skip
OPENCLAWS = """
import { join } from "node:path"; import { pathToFileURL } from "node:url";
const [, , dist, calls] = process.argv;
const sdk = await import(pathToFileURL(join(dist, "plugin-sdk", "gateway-runtime.js")).href);
for (const [method, params] of Object.entries(JSON.parse(calls)))
  await sdk.callGatewayFromCli(method, { timeout: "20000", json: true }, params, { sharedStateMode: "read-only" });
process.exit(0);
"""


def without_ids(frames):
    said = []
    for frame in frames:
        frame = json.loads(json.dumps(frame))
        frame.pop("id")
        frame["params"].get("client", {}).pop("instanceId", None)
        said.append(frame)
    return said


async def test_core_sends_what_openclaws_own_client_sends(tmp_path):
    assert set(PARAMS) == set(SCOPES)  # every method Core calls is compared
    runtime = Runtime(Path(RUNTIME))
    fake = await FakeGateway().start()
    try:
        for folder in ("home", "state"):
            (tmp_path / folder).mkdir()
        auth = {"mode": "token", "token": TOKEN}
        config = tmp_path / "openclaw.json"
        config.write_text(json.dumps({"gateway": {"mode": "local", "port": fake.port, "auth": auth}}))
        script = tmp_path / "theirs.mjs"
        script.write_text(OPENCLAWS)
        env = {
            "PATH": f"{runtime.node.parent}:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
            "OPENCLAW_CONFIG_PATH": str(config), "OPENCLAW_STATE_DIR": str(tmp_path / "state"),
            "OPENCLAW_NO_RESPAWN": "1", "OPENCLAW_CONFIG_READONLY": "1", "DO_NOT_TRACK": "1",
        }  # fmt: skip
        argv = [str(runtime.node), str(script), str(runtime.openclaw_entry.parent / "dist"), json.dumps(PARAMS)]
        process = await asyncio.create_subprocess_exec(*argv, env=env, stdout=-1, stderr=-1)
        _, said = await asyncio.wait_for(process.communicate(), 60)
        assert process.returncode == 0, said.decode()[-500:]
        theirs, fake.frames = without_ids(fake.frames), []
        token = tmp_path / "gateway.token"
        token.write_text(TOKEN)
        for method, params in PARAMS.items():
            await call(Gateway(fake.port, token), method, params, seconds=10)
        ours = without_ids(fake.frames)
    finally:
        await fake.stop()
    assert len(theirs) == 2 * len(PARAMS)
    assert ours == theirs
