"""The gateway's own runtime (spec 4.6 "own installation", 7.1, D30): a pinned Node, a pinned OpenClaw, the adapter
plugin and the klepa-openclaw wrapper, in Klepa's program folder and apart from any other OpenClaw on the Mac.

- Node comes from nodejs.org as one archive, checked against the SHA-256 pinned here before anything is unpacked.
- OpenClaw comes from npm with the lockfile that ships with Core, so npm checks every package against its integrity
  hash, and no package runs an install script.
- Each version lives in a folder of its own, so a new version never half-replaces a working one.
- The wrapper and the launchd agent start OpenClaw with the same environment: Core's config and state paths, external
  supervision, no respawn, a config OpenClaw cannot write (spec 4.6). The wrapper starts from an empty environment, so
  nothing from the owner's shell (an API key, a proxy) leaks into it.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from .reference import HostLayout, model_profile

NODE_VERSION = "24.24.0"
NODE_ARCHIVE = f"node-v{NODE_VERSION}-darwin-arm64.tar.xz"
NODE_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/{NODE_ARCHIVE}"
NODE_SHA256 = "b44dda7ea8b483f634fc68905757ce3f75f20a52467d748a12dfc364eb605960"
NODE_MAX_BYTES = 100 * 1024 * 1024
OPENCLAW_VERSION = "2026.12.16"
OFFLINE_OWNERSHIP = "exclusive offline state ownership"  # OpenClaw's refusal while a gateway owns its state
PROFILE = "klepa"
OWNERSHIP_MANAGER = "klepa-core"
STATE_VERSION = "state.version"  # in the host folder: the OpenClaw the gateway's state was last made ready for
DOCTOR_SECONDS = 900.0
ADAPTER_FILES = ("index.ts", "mcp.ts", "openclaw.plugin.json", "package.json")
RUNTIME_FILES = ("package.json", "package-lock.json")
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


class HostRuntimeError(Exception):
    """The runtime could not be installed or does not work. The message says what to do."""


Fetch = Callable[[str, Path, int], None]
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _run_attached(
    argv: Sequence[str], *, env: dict[str, str] | None = None, timeout: float = 900.0, input: str | None = None
) -> subprocess.CompletedProcess[str]:
    """A command the person at the terminal takes part in (the ChatGPT sign-in): its output goes to the terminal, never
    into Core's hands or logs."""
    return subprocess.run(list(argv), env=env, timeout=timeout, check=False, text=True)


def _run(
    argv: Sequence[str], *, env: dict[str, str] | None = None, timeout: float = 600.0, input: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv), capture_output=True, text=True, check=False, env=env, timeout=timeout, input=input
    )


def _fetch(url: str, target: Path, limit: int) -> None:
    """Download `url` into `target`, refusing more than `limit` bytes."""
    if not url.startswith("https://"):
        raise HostRuntimeError(f"refusing to download over plain HTTP: {url}")
    with urllib.request.urlopen(url, timeout=60) as response, target.open("wb") as out:
        size = 0
        while chunk := response.read(1 << 20):
            size += len(chunk)
            if size > limit:
                raise HostRuntimeError(f"{url} is larger than {limit} bytes")
            out.write(chunk)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def packaged(*parts: str) -> Path:
    """A file Core ships for the gateway: the adapter plugin or the runtime's lockfile."""
    return Path(str(resources.files("klepa_core.host").joinpath("openclaw", *parts)))


@dataclass(frozen=True)
class Runtime:
    root: Path

    @property
    def downloads(self) -> Path:
        return self.root / "downloads"

    @property
    def node_dir(self) -> Path:
        return self.root / f"node-v{NODE_VERSION}"

    @property
    def node(self) -> Path:
        return self.node_dir / "bin" / "node"

    @property
    def npm(self) -> Path:
        return self.node_dir / "bin" / "npm"

    @property
    def openclaw_dir(self) -> Path:
        """A folder per lockfile: a new lockfile never rebuilds the packages a running gateway uses."""
        return self.root / f"openclaw-{OPENCLAW_VERSION}-{_lockfile_tag()}"

    @property
    def openclaw_entry(self) -> Path:
        return self.openclaw_dir / "node_modules" / "openclaw" / "openclaw.mjs"

    @property
    def brave_dir(self) -> Path:
        """The web search provider's plugin (#63): OpenClaw's own, from the same lockfile; loaded only with search on."""
        return self.openclaw_dir / "node_modules" / "@openclaw" / "brave-plugin"

    @property
    def adapter_dir(self) -> Path:
        return self.root / "adapter"

    @property
    def wrapper(self) -> Path:
        return self.root / "bin" / "klepa-openclaw"


@functools.cache
def _lockfile_tag() -> str:
    """The OpenClaw folder's key: the lockfile that ships with Core."""
    return sha256_of(packaged("runtime", "package-lock.json"))[:12]


def lock_tag() -> str:
    """What an upgrade compares, old version's python against the new one's (upgrade.runtime_pins), to run `host
    install`: the lockfile and the local search's pinned files, so a release that brings or changes those fetches them
    (0.3.58: the test install upgraded with no fetch). The OpenClaw folder keeps the lockfile's tag alone."""
    from .memoryassets import PINS  # reference imports memoryassets, and this module imports reference

    pins = f"{PINS.server_sha256}:{PINS.model_sha256}"
    return hashlib.sha256(f"{_lockfile_tag()}:{pins}".encode()).hexdigest()[:12]


def gateway_env(runtime: Runtime, layout: HostLayout) -> dict[str, str]:
    """The whole environment of every OpenClaw process the engine starts (spec 4.6, 7.1)."""
    return {
        "PATH": f"{runtime.node.parent}:{SYSTEM_PATH}",
        "HOME": str(layout.home),
        "OPENCLAW_CONFIG_PATH": str(layout.config_path),
        "OPENCLAW_STATE_DIR": str(layout.state_dir),
        "OPENCLAW_SUPERVISOR_MODE": "external",
        "OPENCLAW_SERVICE_REPAIR_POLICY": "external",
        "OPENCLAW_NO_RESPAWN": "1",
        "OPENCLAW_CONFIG_READONLY": "1",
        "OPENCLAW_TRAJECTORY": "0",  # its debug recorder keeps tool calls and results past the masks (#644)
        "DO_NOT_TRACK": "1",
        "NO_COLOR": "1",
    }


def openclaw_argv(runtime: Runtime, *args: str) -> list[str]:
    return [str(runtime.node), str(runtime.openclaw_entry), "--profile", PROFILE, *args]


GATEWAY_CALL = Path(__file__).parent / "openclaw" / "gateway-call.mjs"


def gateway_call(
    runtime: Runtime,
    layout: HostLayout,
    method: str,
    params: dict[str, object],
    *,
    timeout_ms: int,
    run: Runner = _run,
    timeout: float = 120.0,
) -> dict[str, object]:
    """One gateway RPC call, its params through stdin (#310, #337): `openclaw gateway call` takes them only on its
    command line, which macOS shows to every local user. Its error may name them: callers log only its kind."""
    argv = [str(runtime.node), str(GATEWAY_CALL), str(runtime.openclaw_entry.parent)]
    request = json.dumps({"method": method, "params": params, "timeoutMs": timeout_ms})
    env = gateway_env(runtime, layout) | {"OPENCLAW_PROFILE": PROFILE}  # as the CLI's --profile sets it
    try:
        result = run(argv, env=env, timeout=timeout, input=request)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HostRuntimeError(f"gateway call {method} did not run: {type(exc).__name__}") from None
    lines = [line for line in result.stdout.split("\n") if line.strip()]  # not splitlines: U+2028 is in JSON
    try:
        answer = json.loads(lines[-1]) if lines else None  # the answer is the last line (gateway-call.mjs)
    except ValueError:
        answer = None
    if result.returncode != 0 or not isinstance(answer, dict):
        detail = (result.stdout.strip() or result.stderr.strip())[-300:]
        raise HostRuntimeError(f"gateway call {method} failed: {detail}")
    return answer


def ensure_node(
    runtime: Runtime,
    *,
    fetch: Fetch = _fetch,
    run: Runner = _run,
    say: Callable[[str], None] = print,
    url: str = NODE_URL,
    archive_sha256: str = NODE_SHA256,
    version: str = NODE_VERSION,
) -> None:
    """Node of the pinned version in its own folder; downloaded and checked only when missing."""
    if _node_version(runtime, run) == f"v{version}":
        return
    if url == NODE_URL and (sys.platform, platform.machine()) != ("darwin", "arm64"):
        raise HostRuntimeError("the pinned Node is built for Macs with Apple silicon, and this machine is not one")
    runtime.downloads.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = runtime.downloads / Path(url).name
    if not archive.exists() or sha256_of(archive) != archive_sha256:
        say(f"Downloading {archive.name} from {url} (about 27 MB), checked against SHA-256 {archive_sha256[:16]}…")
        partial = archive.with_name(archive.name + ".partial")
        partial.unlink(missing_ok=True)
        fetch(url, partial, NODE_MAX_BYTES)
        if sha256_of(partial) != archive_sha256:
            partial.unlink()
            raise HostRuntimeError(f"{archive.name} does not match its pinned SHA-256; nothing was installed")
        partial.replace(archive)
    unpacked = runtime.node_dir.with_name(runtime.node_dir.name + ".partial")
    shutil.rmtree(unpacked, ignore_errors=True)
    unpacked.mkdir(parents=True)
    try:
        _unpack(archive, unpacked)
    except (HostRuntimeError, tarfile.TarError, KeyError, OSError) as exc:
        shutil.rmtree(unpacked, ignore_errors=True)
        raise HostRuntimeError(f"the Node archive cannot be unpacked safely: {exc}") from None
    shutil.rmtree(runtime.node_dir, ignore_errors=True)
    unpacked.replace(runtime.node_dir)
    found = _node_version(runtime, run)
    if found != f"v{version}":
        raise HostRuntimeError(f"the unpacked Node reports {found or 'nothing'}, not v{version}")


def _unpack(archive: Path, target: Path) -> None:
    """Unpack the archive's one top folder into `target`: no absolute paths, no links out of the folder."""
    top = archive.name.removesuffix(".tar.xz")
    with tarfile.open(archive) as tar:
        members = []
        for member in tar.getmembers():
            path = Path(member.name)
            if path.parts[:1] != (top,):
                raise HostRuntimeError(f"it holds a file outside {top}/")
            member.name = str(Path(*path.parts[1:])) if len(path.parts) > 1 else "."
            members.append(member)
        tar.extractall(target, members=members, filter="data")


def _node_version(runtime: Runtime, run: Runner) -> str | None:
    if not runtime.node.exists():
        return None
    result = run([str(runtime.node), "--version"], env={"PATH": SYSTEM_PATH}, timeout=30)
    return result.stdout.strip() if result.returncode == 0 else None


def ensure_openclaw(runtime: Runtime, *, run: Runner = _run, say: Callable[[str], None] = print) -> None:
    """OpenClaw of the pinned version from the lockfile that ships with Core; npm runs no install scripts."""
    runtime.openclaw_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    changed = False
    for name in RUNTIME_FILES:
        source, target = packaged("runtime", name), runtime.openclaw_dir / name
        if not target.exists() or target.read_bytes() != source.read_bytes():
            shutil.copyfile(source, target)
            changed = True
    if not changed and _openclaw_version(runtime, run) == OPENCLAW_VERSION:
        return
    say(f"Installing OpenClaw {OPENCLAW_VERSION} with npm from its pinned lockfile (about 640 MB)…")
    env = {
        "PATH": f"{runtime.node.parent}:{SYSTEM_PATH}",
        "HOME": str(Path.home()),
        "npm_config_registry": "https://registry.npmjs.org/",
        "npm_config_update_notifier": "false",
    }
    result = run(
        [
            str(runtime.npm),
            "ci",
            "--omit=dev",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--prefix",
            str(runtime.openclaw_dir),
        ],
        env=env,
        timeout=1800,
    )
    if result.returncode != 0:
        raise HostRuntimeError(f"npm ci failed: {result.stderr.strip()[-500:]}")
    found = _openclaw_version(runtime, run)
    if found != OPENCLAW_VERSION:
        raise HostRuntimeError(f"the installed OpenClaw reports {found or 'nothing'}, not {OPENCLAW_VERSION}")


def _openclaw_version(runtime: Runtime, run: Runner) -> str | None:
    if not runtime.openclaw_entry.exists() or not runtime.node.exists():
        return None
    result = run([str(runtime.node), str(runtime.openclaw_entry), "--version"], env={"PATH": SYSTEM_PATH}, timeout=60)
    words = result.stdout.split()
    return words[1] if result.returncode == 0 and len(words) > 1 and words[0] == "OpenClaw" else None


def install_adapter(runtime: Runtime) -> bool:
    """Copy the adapter plugin that ships with Core into the runtime. True when any of its files changed: its code,
    its manifest or its package file, each of which a running gateway read at its start."""
    runtime.adapter_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    changed = False
    for name in ADAPTER_FILES:
        source, target = packaged("adapter", name), runtime.adapter_dir / name
        if not target.exists() or target.read_bytes() != source.read_bytes():
            write_private(target, source.read_bytes())
            changed = True
    return changed


def adapter_sha256() -> str:
    """The SHA-256 the running adapter must report: the code that ships with this Core."""
    return sha256_of(packaged("adapter", "index.ts"))


def write_wrapper(runtime: Runtime, layout: HostLayout) -> Path:
    """klepa-openclaw: OpenClaw as the engine runs it, for the owner's terminal. It never touches ~/.openclaw."""
    env = gateway_env(runtime, layout)
    keep = " ".join(f'{name}="${{{name}:-}}"' for name in ("TERM", "LANG", "LC_ALL"))
    lines = [
        "#!/bin/sh",
        "# OpenClaw as the Klepa engine runs it: its own Node, config and state, never ~/.openclaw.",
        f"exec /usr/bin/env -i {keep} \\",
        *(f"  {name}={shlex.quote(value)} \\" for name, value in env.items()),
        "  " + " ".join(shlex.quote(part) for part in openclaw_argv(runtime)) + ' "$@"',
        "",
    ]
    runtime.wrapper.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(runtime.wrapper, "\n".join(lines).encode("utf-8"))
    runtime.wrapper.chmod(0o700)
    return runtime.wrapper


def openclaw_json(
    runtime: Runtime, layout: HostLayout, *args: str, run: Runner = _run, timeout: float = 120.0
) -> dict[str, object]:
    """Run an OpenClaw command with --json in the engine's environment and return its answer. A command that fails
    raises, whatever it printed: OpenClaw prints its errors as JSON too."""
    try:
        result = run(openclaw_argv(runtime, *args, "--json"), env=gateway_env(runtime, layout), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HostRuntimeError(f"openclaw {' '.join(args)} did not run: {exc}") from None
    try:
        answer = json.loads(result.stdout)
    except ValueError:
        answer = None
    if result.returncode != 0 or not isinstance(answer, dict):
        detail = (result.stdout.strip() or result.stderr.strip())[-300:]
        raise HostRuntimeError(f"openclaw {' '.join(args)} failed: {detail}")
    return answer


def model_token_stored(
    runtime: Runtime, layout: HostLayout, provider: str = "anthropic", *, run: Runner = _run
) -> bool | None:
    """Whether the gateway's auth store holds the model's profile; None when OpenClaw cannot tell now: since 2026.10
    nothing reads its state while a gateway owns it, and another offline command may hold it for a moment. Only an
    answer without the profile says it is missing. Whether the token still works only a call shows."""
    try:
        answer = openclaw_json(runtime, layout, "models", "auth", "list", "--provider", provider, run=run)
    except HostRuntimeError:
        return None
    profiles = answer.get("profiles")
    return isinstance(profiles, list) and any(
        isinstance(profile, dict) and profile.get("id") == model_profile(provider) for profile in profiles
    )


def validate_config(runtime: Runtime, layout: HostLayout, *, run: Runner = _run) -> None:
    answer = openclaw_json(runtime, layout, "config", "validate", run=run)
    if answer.get("valid") is not True:
        raise HostRuntimeError(f"OpenClaw refuses the rendered config: {json.dumps(answer)[:500]}")


def state_is_new(layout: HostLayout) -> bool:
    """Whether OpenClaw has written nothing in the gateway's state yet."""
    return not layout.state_dir.is_dir() or not any(layout.state_dir.iterdir())


def state_version(layout: HostLayout) -> str | None:
    try:
        return (layout.host_dir / STATE_VERSION).read_text().strip() or None
    except FileNotFoundError:
        return None


def state_ready(layout: HostLayout) -> bool:
    """Whether the pinned OpenClaw may start on the state: a new one, or one made ready for this very version.
    OpenClaw migrates some of its state only through Doctor, and refuses readiness on a state it has not migrated."""
    return state_version(layout) == OPENCLAW_VERSION or state_is_new(layout)


def mark_state_ready(layout: HostLayout) -> None:
    write_private(layout.host_dir / STATE_VERSION, f"{OPENCLAW_VERSION}\n".encode())


def migrate_state(
    runtime: Runtime, layout: HostLayout, *, run: Runner = _run, say: Callable[[str], None] = print
) -> None:
    """Let the pinned OpenClaw's Doctor migrate a state an older one left, as OpenClaw's own updater does after an
    install. Nothing may own the state meanwhile. Doctor keeps backups beside it; older builds refuse what it
    writes, so the step is one way. Its output stays in the logs folder, private."""
    say(f"Migrating the gateway's state for OpenClaw {OPENCLAW_VERSION}; OpenClaw keeps backups beside it")
    log = layout.logs_dir / f"doctor-{OPENCLAW_VERSION}.log"
    try:
        result = run(
            openclaw_argv(runtime, "doctor", "--fix", "--non-interactive"),
            env=gateway_env(runtime, layout),
            timeout=DOCTOR_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HostRuntimeError(f"openclaw doctor did not run: {exc}") from None
    write_private(log, (result.stdout + result.stderr).encode())
    if result.returncode != 0:
        raise HostRuntimeError(f"OpenClaw could not migrate the gateway's state; what it said is in {log}")
    mark_state_ready(layout)


def claim_ownership(runtime: Runtime, layout: HostLayout, *, run: Runner = _run) -> None:
    """Make Core the only manager of the gateway's state database (spec 4.6). A state Core manages already needs no
    claim: OpenClaw 2026.10 refuses one while a gateway runs. Looking is read-only."""
    try:
        current = openclaw_json(runtime, layout, "database", "ownership", "status", run=run).get("ownership")
    except HostRuntimeError:
        current = None
    if isinstance(current, dict) and current.get("managerId") == OWNERSHIP_MANAGER:
        return
    try:
        answer = openclaw_json(
            runtime, layout, "database", "ownership", "claim", "--manager", OWNERSHIP_MANAGER, run=run
        )
    except HostRuntimeError as exc:
        raise HostRuntimeError(f"OpenClaw refused the ownership claim (stop Core, then install again): {exc}") from None
    ownership = answer.get("ownership")
    if not isinstance(ownership, dict) or ownership.get("managerId") != OWNERSHIP_MANAGER:
        raise HostRuntimeError(f"OpenClaw refused the ownership claim: {str(answer.get('error', answer))[:300]}")


def write_private(path: Path, data: bytes) -> None:
    """Replace a file atomically, mode 0600, through a temporary file of its own: two writers never share one, and a
    failed write leaves the old file and no temporary one."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
