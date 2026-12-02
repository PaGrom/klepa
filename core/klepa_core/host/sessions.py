"""Core forgets the gateway's sessions itself (#93).

In OpenClaw 2026.10.33 a reset only puts a boundary into a session: the old rows stay in the gateway's store, every
picture the model saw among them, until the store reaches its 10 GB budget. A delete with the transcript removes
them, but keeps the transcript as a compressed archive whose path the answer names; and with no reset after it, the
next turn would carry earlier messages from the Telegram plugin's message cache (proven live). So a forget is all
three: delete with the transcript, unlink the archive, reset.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import runtime as rt
from .reference import HostLayout
from .runtime import Runner, Runtime


def forget(runtime: Runtime, layout: HostLayout, key: str, *, run: Runner = rt._run) -> bool:
    """Forget one session of Core's own gateway: True once it was deleted with its transcript, its archive removed,
    and it was reset. A missing session is reset all the same; anything that fails fails the forget, to be tried
    again."""
    try:
        deleted = rt.openclaw_json(
            runtime,
            layout,
            "gateway",
            "call",
            "sessions.delete",
            "--params",
            json.dumps({"key": key, "deleteTranscript": True}),
            run=run,
        )
        if deleted.get("ok", True) is False:
            return False
        state = (layout.host_dir / "state").resolve()
        archived = deleted.get("archived")
        for name in archived if isinstance(archived, list) else []:
            path = Path(str(name)).resolve()
            if path.is_relative_to(state) and ".deleted." in path.name:  # the gateway's own archive, nothing else
                path.unlink(missing_ok=True)
        reset = rt.openclaw_json(
            runtime,
            layout,
            "gateway",
            "call",
            "sessions.reset",
            "--params",
            json.dumps({"key": key, "reason": "reset"}),
            run=run,
        )
    except (rt.HostRuntimeError, OSError):
        return False
    return reset.get("ok", True) is not False
