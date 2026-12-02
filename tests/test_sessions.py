"""#93: Core forgets the gateway's sessions itself: delete with the transcript, remove the archive the gateway names,
then reset, so no earlier turn reaches the next one."""

import json
import subprocess

from klepa_core.host import runtime as rt
from klepa_core.host.reference import HostLayout
from klepa_core.host.sessions import forget

KEY = "agent:main:telegram:direct:42"


class Gateway:
    """The CLI's `gateway call` as forget uses it: records each call and answers from a script."""

    def __init__(self, delete=None, *, delete_code=0, reset_code=0):
        self.calls = []
        self.delete = {"ok": True, "key": KEY, "deleted": True, "archived": []} if delete is None else delete
        self.delete_code = delete_code
        self.reset_code = reset_code

    def __call__(self, argv, *, env=None, timeout=600.0, input=None):
        method = argv[argv.index("call") + 1]
        params = json.loads(argv[argv.index("--params") + 1])
        self.calls.append((method, params))
        if method == "sessions.delete":
            return subprocess.CompletedProcess(argv, self.delete_code, json.dumps(self.delete), "")
        return subprocess.CompletedProcess(argv, self.reset_code, json.dumps({"ok": True, "key": KEY}), "")


def setup(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")
    sessions = layout.host_dir / "state" / "agents" / "main" / "sessions"
    sessions.mkdir(parents=True)
    return runtime, layout, sessions


def test_forget_deletes_with_the_transcript_removes_its_archive_then_resets(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    archive = sessions / "abc.jsonl.deleted.2026-12-02T07-43-46.788Z.fd84.zst"
    archive.write_bytes(b"pictures")
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(archive)]})
    assert forget(runtime, layout, KEY, run=gateway) is True
    assert gateway.calls == [
        ("sessions.delete", {"key": KEY, "deleteTranscript": True}),
        ("sessions.reset", {"key": KEY, "reason": "reset"}),
    ]
    assert not archive.exists()


def test_forget_never_unlinks_a_path_outside_the_state_folder_or_not_deleted(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    outside = tmp_path / "x.jsonl.deleted.1.zst"
    kept = sessions / "abc.jsonl"
    for path in (outside, kept):
        path.write_bytes(b"keep")
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(outside), str(kept)]})
    assert forget(runtime, layout, KEY, run=gateway) is True
    assert outside.exists()
    assert kept.exists()


def test_a_missing_session_is_still_reset(tmp_path):
    runtime, layout, _ = setup(tmp_path)
    gateway = Gateway({"ok": True, "key": KEY, "deleted": False, "archived": []})  # as the gateway answers it live
    assert forget(runtime, layout, KEY, run=gateway) is True
    assert [method for method, _ in gateway.calls] == ["sessions.delete", "sessions.reset"]


def test_a_failed_delete_is_no_reset_and_fails(tmp_path):
    runtime, layout, _ = setup(tmp_path)
    gateway = Gateway({"ok": False, "error": "gateway closed"}, delete_code=1)
    assert forget(runtime, layout, KEY, run=gateway) is False
    assert [method for method, _ in gateway.calls] == ["sessions.delete"]


def test_a_failed_reset_fails(tmp_path):
    runtime, layout, _ = setup(tmp_path)
    assert forget(runtime, layout, KEY, run=Gateway(reset_code=1)) is False


def test_an_archive_already_gone_is_no_failure(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    gone = sessions / "abc.jsonl.deleted.1.zst"
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(gone)]})
    assert forget(runtime, layout, KEY, run=gateway) is True
