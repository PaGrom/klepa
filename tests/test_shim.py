"""The install's own `klepa` command (#242): written by install.sh, it finds its install by its folder and runs the
agent's Python (its plist read with awk, as install.sh does), else the newest venv that imports klepa_core. Under a
fake HOME whose path has a space."""

import os
import plistlib
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "install.sh"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="sh")


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home dir"
    (path / "Library" / "LaunchAgents").mkdir(parents=True)
    return path


def klepa_dir(home, name):
    base = home / "Library" / "Application Support" / "Klepa"
    return base if name is None else base / name


def command(home, name="family"):
    folder = klepa_dir(home, name)
    folder.mkdir(parents=True, exist_ok=True)
    script = f'set -euo pipefail\nsource "{SCRIPT}"\nwrite_command "{folder}"\n'
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "KLEPA_INSTALL_LIB": "1"}
    subprocess.run(["/bin/bash", "-c", script], env=env, check=True, capture_output=True, timeout=30)
    return folder / "klepa"


def python(path, *, works=True, tag=None):
    """A stub Python: answers the klepa_core check (or fails it), else prints its tag and each argument on a line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    check = "exit 0" if works else "exit 1"
    path.write_text(
        f'#!/bin/sh\nif [ "$1 $2" = "-I -c" ]; then {check}; fi\necho {tag or path.parent.parent.name}\n'
        'for arg in "$@"; do echo "$arg"; done\n'
    )
    path.chmod(0o755)
    return path


def agent(home, label, python_path):
    """The agent's plist, as plistlib writes it (Core's service install does)."""
    plist = {"Label": label, "ProgramArguments": [str(python_path), "-m", "klepa_core", "run"]}
    (home / "Library" / "LaunchAgents" / f"{label}.plist").write_bytes(plistlib.dumps(plist))


def run(home, command_path, *args):
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    return subprocess.run([str(command_path), *args], env=env, capture_output=True, text=True, timeout=30)


def test_runs_the_agents_python_with_its_arguments(home):
    cmd = command(home)
    stub = python(home / "elsewhere" / "bin" / "python", tag="agent")
    agent(home, "klepa.family.core", stub)
    out = run(home, cmd, "status", "--config", "/a b")
    assert out.stdout.splitlines() == ["agent", "-m", "klepa_core", "status", "--config", "/a b"]


def test_without_an_agent_runs_the_newest_working_venv(home):
    cmd = command(home)
    for version, works in (("0.3.8", True), ("0.3.9", True), ("0.3.10", False)):
        python(cmd.parent / f"venv-{version}" / "bin" / "python", works=works)
    assert run(home, cmd).stdout.splitlines()[0] == "venv-0.3.9"


def test_the_legacy_venv_is_tried_last(home):
    cmd = command(home, None)
    python(cmd.parent / "venv" / "bin" / "python")
    python(cmd.parent / "venv-0.3.1" / "bin" / "python", works=False)
    assert run(home, cmd).stdout.splitlines()[0] == "venv"


@pytest.mark.parametrize(("name", "label"), [(None, "klepa.core"), ("rehearsal", "klepa.rehearsal.core")])
def test_the_label_comes_from_the_folder(home, name, label):
    cmd = command(home, name)
    stub = python(home / "a & <b>" / "bin" / "python", tag="agent")  # XML escapes undone
    agent(home, "klepa.other.core", home / "gone" / "python")  # another install's agent is never read
    agent(home, label, stub)
    assert run(home, cmd).stdout.splitlines()[0] == "agent"


def test_a_plist_whose_python_is_gone_falls_back_to_the_venvs(home):
    cmd = command(home)
    python(cmd.parent / "venv-0.3.9" / "bin" / "python")
    agent(home, "klepa.family.core", home / "gone" / "python")
    out = run(home, cmd)
    assert out.stdout.splitlines()[0] == "venv-0.3.9"


def test_no_plist_runs_the_venv_without_noise(home):
    cmd = command(home)
    python(cmd.parent / "venv-0.3.9" / "bin" / "python")
    out = run(home, cmd)
    assert (out.returncode, out.stderr, out.stdout.splitlines()[0]) == (0, "", "venv-0.3.9")


def test_no_usable_venv_exits_1_with_one_line(home):
    cmd = command(home)
    python(cmd.parent / "venv-0.3.9" / "bin" / "python", works=False)
    out = run(home, cmd)
    assert out.returncode == 1
    assert len(out.stderr.splitlines()) == 1
    assert out.stderr.startswith("klepa: ")
