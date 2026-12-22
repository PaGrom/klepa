import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

from klepa_core.host import runtime as rt
from klepa_core.host.reference import HostLayout

VERSION = "9.9.9"
TOP = "node-v9.9.9-darwin-arm64"


def node_archive(
    path: Path, *, extra: list[tuple[str, bytes]] | None = None, link: tuple[str, str] | None = None
) -> str:
    """A small stand-in for Node's archive: bin/node prints its version. Returns its SHA-256."""
    with tarfile.open(path, "w:xz") as tar:
        for name, data, mode in [
            (f"{TOP}/bin/node", f"#!/bin/sh\necho v{VERSION}\n".encode(), 0o755),
            (f"{TOP}/README.md", b"node\n", 0o644),
            *((name, data, 0o644) for name, data in extra or []),
        ]:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))
        if link is not None:
            info = tarfile.TarInfo(link[0])
            info.type, info.linkname = tarfile.SYMTYPE, link[1]
            tar.addfile(info)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copying(source: Path, calls: list[str]):
    def fetch(url: str, target: Path, limit: int) -> None:
        calls.append(url)
        target.write_bytes(source.read_bytes())

    return fetch


def ensure(runtime, archive: Path, digest: str, calls: list[str]) -> None:
    rt.ensure_node(
        runtime,
        fetch=copying(archive, calls),
        say=lambda line: None,
        url=f"https://nodejs.example/{archive.name}",
        archive_sha256=digest,
        version=VERSION,
    )


def test_node_is_downloaded_checked_and_unpacked_once(tmp_path):
    archive = tmp_path / f"{TOP}.tar.xz"
    digest = node_archive(archive)
    runtime = rt.Runtime(tmp_path / "runtime")
    calls: list[str] = []
    ensure(runtime, archive, digest, calls)
    assert subprocess.run([runtime.node], capture_output=True, text=True).stdout.strip() == f"v{VERSION}"
    assert (runtime.node_dir / "README.md").exists()
    assert (runtime.downloads / archive.name).exists()
    ensure(runtime, archive, digest, calls)
    assert len(calls) == 1  # the second time Node was there already


def test_an_archive_that_does_not_match_its_checksum_installs_nothing(tmp_path):
    archive = tmp_path / f"{TOP}.tar.xz"
    node_archive(archive)
    runtime = rt.Runtime(tmp_path / "runtime")
    with pytest.raises(rt.HostRuntimeError, match="SHA-256"):
        ensure(runtime, archive, "0" * 64, [])
    assert not runtime.node_dir.exists()
    assert list(runtime.downloads.iterdir()) == []


@pytest.mark.parametrize(
    ("extra", "link", "message"),
    [
        ([("elsewhere/file", b"x")], None, "outside"),
        ([], (f"{TOP}/bin/escape", "../../../../etc/passwd"), "Node archive"),
    ],
)
def test_an_archive_that_reaches_outside_its_folder_is_refused(tmp_path, extra, link, message):
    archive = tmp_path / f"{TOP}.tar.xz"
    digest = node_archive(archive, extra=extra, link=link)
    runtime = rt.Runtime(tmp_path / "runtime")
    with pytest.raises(rt.HostRuntimeError, match=message):
        ensure(runtime, archive, digest, [])
    assert not runtime.node_dir.exists()


class FakeRunner:
    """npm and node as the tests need them: npm ci leaves an OpenClaw behind."""

    def __init__(self, runtime, *, npm_fails: bool = False, reports: str = rt.OPENCLAW_VERSION) -> None:
        self.runtime = runtime
        self.npm_fails = npm_fails
        self.reports = reports
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def __call__(self, argv, *, env=None, timeout=600.0):
        argv = [str(part) for part in argv]
        self.calls.append((argv, env))
        if argv[0] == str(self.runtime.npm):
            if self.npm_fails:
                return subprocess.CompletedProcess(argv, 1, "", "npm error code EINTEGRITY")
            self.runtime.openclaw_entry.parent.mkdir(parents=True, exist_ok=True)
            self.runtime.openclaw_entry.write_text("// openclaw\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, f"OpenClaw {self.reports} (3a9d69d)\n", "")


def with_node(runtime) -> None:
    runtime.node.parent.mkdir(parents=True)
    runtime.node.write_text("#!/bin/sh\n")


def test_openclaw_comes_from_the_pinned_lockfile_without_install_scripts(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    with_node(runtime)
    run = FakeRunner(runtime)
    rt.ensure_openclaw(runtime, run=run, say=lambda line: None)
    npm = [call for call in run.calls if call[0][0] == str(runtime.npm)]
    assert len(npm) == 1
    argv, env = npm[0]
    assert argv[1:] == [
        "ci",
        "--omit=dev",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        "--prefix",
        str(runtime.openclaw_dir),
    ]
    assert env is not None
    assert env["PATH"].startswith(str(runtime.node.parent))
    assert "ANTHROPIC_API_KEY" not in env
    lock = json.loads((runtime.openclaw_dir / "package-lock.json").read_text())
    assert lock["packages"]["node_modules/openclaw"]["version"] == rt.OPENCLAW_VERSION
    rt.ensure_openclaw(runtime, run=run, say=lambda line: None)
    assert len([call for call in run.calls if call[0][0] == str(runtime.npm)]) == 1  # nothing to do the second time


def test_a_failed_or_wrong_openclaw_install_is_reported(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    with_node(runtime)
    with pytest.raises(rt.HostRuntimeError, match="EINTEGRITY"):
        rt.ensure_openclaw(runtime, run=FakeRunner(runtime, npm_fails=True), say=lambda line: None)
    with pytest.raises(rt.HostRuntimeError, match=r"not 2026\.12\.16"):
        rt.ensure_openclaw(runtime, run=FakeRunner(runtime, reports="2026.9.5"), say=lambda line: None)


def test_the_adapter_is_copied_and_any_changed_file_counts(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    assert rt.install_adapter(runtime) is True
    assert rt.sha256_of(runtime.adapter_dir / "index.ts") == rt.adapter_sha256()
    assert sorted(path.name for path in runtime.adapter_dir.iterdir()) == sorted(rt.ADAPTER_FILES)
    manifest = json.loads((runtime.adapter_dir / "openclaw.plugin.json").read_text())
    assert manifest["id"] == "klepa-adapter"
    assert rt.install_adapter(runtime) is False
    (runtime.adapter_dir / "openclaw.plugin.json").write_text("{}")  # the manifest alone: the gateway read it too
    assert rt.install_adapter(runtime) is True


def test_the_wrapper_starts_openclaw_with_the_engines_environment_only(tmp_path, monkeypatch):
    runtime = rt.Runtime(tmp_path / "Application Support é" / "runtime")  # a space, as in the real path, and more
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "data" / "host")
    runtime.node.parent.mkdir(parents=True)
    runtime.node.write_text('#!/bin/sh\necho "args: $*"\nenv\n')  # a stand-in that shows what it was given
    runtime.node.chmod(0o755)
    wrapper = rt.write_wrapper(runtime, layout)
    assert os.stat(wrapper).st_mode & 0o777 == 0o700
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak")
    monkeypatch.setenv("HTTPS_PROXY", "http://elsewhere.example")
    out = subprocess.run([wrapper, "models", "list"], capture_output=True, text=True, check=True).stdout
    assert f"args: {runtime.openclaw_entry} --profile klepa models list" in out
    assert f"OPENCLAW_CONFIG_PATH={layout.config_path}" in out
    assert "OPENCLAW_CONFIG_READONLY=1" in out
    assert "OPENCLAW_NO_RESPAWN=1" in out
    assert "leak" not in out
    assert "elsewhere" not in out


def test_the_gateway_environment_is_the_spec_one(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")
    env = rt.gateway_env(runtime, layout)
    assert env["OPENCLAW_SUPERVISOR_MODE"] == "external"
    assert env["OPENCLAW_SERVICE_REPAIR_POLICY"] == "external"
    assert env["OPENCLAW_NO_RESPAWN"] == "1"  # without it a restart leaves the gateway down (spike report, 35)
    assert env["OPENCLAW_CONFIG_READONLY"] == "1"
    assert env["OPENCLAW_TRAJECTORY"] == "0"  # its debug recorder keeps tool calls and results unmasked (#644)
    assert env["OPENCLAW_STATE_DIR"] == str(layout.state_dir)
    assert env["HOME"] == str(layout.home)  # the gateway's own: nothing of the owner's by default paths


def answering(answer: dict, *, first: dict | None = None):
    """OpenClaw answering every command with `answer`, or the first one with `first`."""
    calls = []

    def run(argv, *, env=None, timeout=600.0):
        calls.append([str(part) for part in argv])
        given = first if first is not None and len(calls) == 1 else answer
        return subprocess.CompletedProcess(argv, 0, json.dumps(given), "")

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_the_ownership_claim_must_name_core(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")
    managed = answering({"status": "external", "ownership": {"managerId": "klepa-core"}})
    rt.claim_ownership(runtime, layout, run=managed)
    assert [call[-4:] for call in managed.calls] == [
        ["database", "ownership", "status", "--json"]  # OpenClaw has no `ownership --json` (found on the real one)
    ]  # looked, and Core's: no claim
    free = answering({"status": "external", "ownership": {"managerId": "klepa-core"}}, first={"ownership": None})
    rt.claim_ownership(runtime, layout, run=free)
    assert free.calls[1][-5:] == ["ownership", "claim", "--manager", "klepa-core", "--json"]
    with pytest.raises(rt.HostRuntimeError, match="already claimed"):
        rt.claim_ownership(runtime, layout, run=answering({"error": "already claimed by someone"}))


def test_a_config_openclaw_refuses_stops_the_install(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")
    rt.validate_config(runtime, layout, run=answering({"valid": True, "warnings": []}))
    with pytest.raises(rt.HostRuntimeError, match="refuses"):
        rt.validate_config(runtime, layout, run=answering({"valid": False, "issues": [{"path": "tools"}]}))


def test_downloads_are_https_only(tmp_path):
    with pytest.raises(rt.HostRuntimeError, match="plain HTTP"):
        rt._fetch("http://nodejs.org/dist/node.tar.xz", tmp_path / "x", 10)


def test_a_new_lockfile_installs_into_a_folder_of_its_own(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    digest = hashlib.sha256(rt.packaged("runtime", "package-lock.json").read_bytes()).hexdigest()
    assert runtime.openclaw_dir.name == f"openclaw-2026.12.16-{digest[:12]}"  # the upgrade's key: the test below


def test_private_files_are_replaced_whole_or_not_at_all(tmp_path, monkeypatch):
    target = tmp_path / "openclaw.json"
    rt.write_private(target, b"old")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(rt.os, "replace", full)
    with pytest.raises(OSError, match="No space"):
        rt.write_private(target, b"new")
    assert target.read_bytes() == b"old"
    assert [path.name for path in tmp_path.iterdir()] == ["openclaw.json"]  # no temporary file left


def test_the_pinned_node_is_refused_on_another_kind_of_mac(tmp_path, monkeypatch):
    monkeypatch.setattr(rt.platform, "machine", lambda: "x86_64")

    def never(*args):
        raise AssertionError("nothing may be downloaded")

    with pytest.raises(rt.HostRuntimeError, match="Apple silicon"):
        rt.ensure_node(rt.Runtime(tmp_path / "runtime"), fetch=never, say=lambda line: None)


def test_a_failed_openclaw_command_raises_whatever_it_printed(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")

    def failing(argv, *, env=None, timeout=600.0, input=None):
        return subprocess.CompletedProcess(argv, 1, json.dumps({"ok": False, "error": "unknown method"}), "")

    with pytest.raises(rt.HostRuntimeError, match="unknown method"):
        rt.openclaw_json(runtime, layout, "gateway", "call", "tools.effective", run=failing)


def test_a_running_gateway_leaves_the_model_token_unknown_not_missing(tmp_path):
    """OpenClaw 2026.10 lets nobody read its auth store while a gateway owns the state: that answer is "cannot tell",
    which must not stop the gateway as if the owner had never logged in."""
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")

    def answering(stdout, code=0):
        return lambda argv, **kwargs: subprocess.CompletedProcess(argv, code, stdout, "")

    owned = (  # OpenClaw's real refusal is long; the sentence that matters is far from its end
        '{"error": "Cannot admit models.auth for system/agent credentials in state root /x/state: This operation '
        "requires exclusive offline state ownership. No local mutation was attempted. Inspect openclaw gateway status. "
        "Update the Gateway or fix authentication and retry. To run offline, stop the Gateway through its service "
        'owner, wait for ownership to release, then rerun this exact command.", "code": "OWNER_UNAVAILABLE"}'
    )
    assert rt.model_token_stored(runtime, layout, run=answering(owned, 1)) is None
    busy = '{"error": "OpenClaw state database is busy at /x/state/openclaw.sqlite"}'
    assert rt.model_token_stored(runtime, layout, run=answering(busy, 1)) is None
    assert rt.model_token_stored(runtime, layout, run=answering("not json", 1)) is None
    listed = '{"profiles": [{"id": "anthropic:klepa", "provider": "anthropic", "type": "token"}]}'
    assert rt.model_token_stored(runtime, layout, run=answering(listed)) is True
    assert rt.model_token_stored(runtime, layout, run=answering('{"profiles": []}')) is False  # only an answer says no


def test_token_stored_lists_the_provider(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")
    seen = []

    def run(argv, **kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, '{"profiles": [{"id": "openai:klepa"}]}', "")

    assert rt.model_token_stored(runtime, layout, "openai", run=run) is True
    assert seen[-1][seen[-1].index("--provider") + 1] == "openai"
    assert rt.model_token_stored(runtime, layout, run=run) is False  # anthropic:klepa is not listed


# ---- #310, #337: the gateway's RPC without the params on a command line ----
def test_a_gateway_call_hands_its_params_through_stdin_never_argv(tmp_path):
    """macOS shows every process's arguments to every local user: a person's words never go there."""
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")
    seen = {}

    def answering(argv, *, env=None, timeout=600.0, input=None):
        seen.update(argv=argv, env=env, input=input, timeout=timeout)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"status": "accepted"}), "")

    params = {"message": "a private word", "sessionKey": "agent:main:x"}
    answer = rt.gateway_call(runtime, layout, "agent", params, timeout_ms=30000, run=answering, timeout=45)
    assert answer == {"status": "accepted"}
    assert "a private word" not in " ".join(seen["argv"])
    assert seen["argv"][:2] == [str(runtime.node), str(rt.GATEWAY_CALL)]
    assert seen["argv"][2] == str(runtime.openclaw_entry.parent)
    assert json.loads(seen["input"]) == {"method": "agent", "params": params, "timeoutMs": 30000}
    assert seen["env"]["OPENCLAW_PROFILE"] == rt.PROFILE
    assert seen["env"]["OPENCLAW_STATE_DIR"] == str(layout.state_dir)
    assert seen["timeout"] == 45
    assert rt.GATEWAY_CALL.is_file()


@pytest.mark.parametrize(
    ("code", "stdout", "stderr"),
    [(1, "", "Error: a private word was refused"), (0, "not json", ""), (0, "[1]", "")],
)
def test_a_failed_gateway_call_raises_naming_its_method(tmp_path, code, stdout, stderr):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")

    def failing(argv, **kwargs):
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    with pytest.raises(rt.HostRuntimeError) as raised:
        rt.gateway_call(runtime, layout, "agent", {"message": "a private word"}, timeout_ms=1, run=failing)
    assert "agent" in str(raised.value)


def test_a_gateway_call_that_does_not_run_raises(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")

    def slow(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    with pytest.raises(rt.HostRuntimeError, match="did not run"):
        rt.gateway_call(runtime, layout, "agent", {}, timeout_ms=1, run=slow)


NODE = shutil.which("node")


def stub_sdk(root: Path, body: str) -> Path:
    """An openclaw package folder whose public gateway runtime is `body`."""
    sdk = root / "openclaw" / "dist" / "plugin-sdk"
    sdk.mkdir(parents=True)
    (sdk / "gateway-runtime.js").write_text(body)
    return root / "openclaw"


@pytest.mark.skipif(NODE is None, reason="needs node")
@pytest.mark.parametrize(
    ("body", "answer"),
    [
        (
            "export async function callGatewayFromCli(method, opts, params, extra) {\n"
            '  console.log("config warning"); process.stdout.write("noise without a newline");\n'
            "  return {method, params, timeout: opts.timeout, mode: extra.sharedStateMode};\n}\n",
            {"method": "agent", "params": {"message": "hi"}, "timeout": "1500", "mode": "read-only"},
        ),
        (
            "export async function callGatewayFromCli() {\n"
            "  setInterval(() => {}, 1000); return {ok: true};\n}\n",  # a handle left open: still ends at once
            {"ok": True},
        ),
        (
            'export async function callGatewayFromCli() { return {text: "a\u2028b"}; }\n',  # JSON leaves it raw
            {"text": "a\u2028b"},
        ),
    ],
)
def test_the_gateway_call_script_answers_through_whatever_the_sdk_prints(tmp_path, body, answer):
    package = stub_sdk(tmp_path, body)
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")

    def real(argv, **kwargs):
        return rt._run([NODE, argv[1], str(package)], **kwargs)

    assert rt.gateway_call(runtime, layout, "agent", {"message": "hi"}, timeout_ms=1500, run=real, timeout=10) == answer


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_gateway_call_script_fails_when_the_sdk_throws(tmp_path):
    package = stub_sdk(tmp_path, 'export async function callGatewayFromCli() { throw new Error("gateway closed"); }\n')
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")

    def real(argv, **kwargs):
        return rt._run([NODE, argv[1], str(package)], **kwargs)

    with pytest.raises(rt.HostRuntimeError, match="gateway closed"):
        rt.gateway_call(runtime, layout, "agent", {}, timeout_ms=1, run=real, timeout=10)


def test_the_upgrades_key_changes_with_the_memory_assets_pins_and_the_openclaw_folder_does_not(monkeypatch, tmp_path):
    """0.3.58 on the test install: an upgrade runs `host install`, which fetches the local search's files, only when
    the runtime's key changes, and the old version's upgrade reads the key from the new python (runtime_pins). So the
    key covers the assets' pins; the OpenClaw folder keeps its lockfile's tag, so no install of it is redone."""
    import dataclasses

    from klepa_core.host import memoryassets

    folder = rt.Runtime(tmp_path).openclaw_dir
    lockfile = hashlib.sha256(rt.packaged("runtime", "package-lock.json").read_bytes()).hexdigest()[:12]
    assert folder.name == f"openclaw-{rt.OPENCLAW_VERSION}-{lockfile}"
    key = rt.lock_tag()
    assert key != lockfile  # 0.3.57's key was the lockfile's alone: an upgrade from it runs host install
    monkeypatch.setattr(memoryassets, "PINS", dataclasses.replace(memoryassets.PINS, model_sha256="0" * 64))
    assert rt.lock_tag() != key
    assert rt.Runtime(tmp_path).openclaw_dir == folder


def test_the_brave_plugin_is_pinned_to_openclaws_version(tmp_path):
    """#63: the search provider's plugin runs inside the gateway: OpenClaw's own, of the same release, checked by npm."""
    lock = json.loads(rt.packaged("runtime", "package-lock.json").read_text())
    plugin = lock["packages"]["node_modules/@openclaw/brave-plugin"]
    assert plugin["version"] == rt.OPENCLAW_VERSION
    assert plugin["resolved"].startswith("https://registry.npmjs.org/@openclaw/brave-plugin/")
    assert plugin["integrity"].startswith("sha512-")
    runtime = rt.Runtime(tmp_path)
    assert runtime.brave_dir == runtime.openclaw_dir / "node_modules" / "@openclaw" / "brave-plugin"
