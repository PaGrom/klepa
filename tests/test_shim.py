"""The install's own `klepa` command (#242): written by install.sh, it finds its install by its folder and runs the
agent's Python (its plist read with awk, as install.sh does), else the newest venv that imports klepa_core. Under a
fake HOME whose path has a space."""

import os
import plistlib
import re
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


def run(home, command_path, *args, **env):
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", **env}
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


@pytest.mark.parametrize(("name", "said"), [("family", "[family]"), (None, "[]")])
def test_the_command_tells_core_whose_it_is(home, name, said):
    """#501: an agent may run another folder's Python, so the Python cannot say whose command was typed."""
    cmd = command(home, name)
    stub = home / "elsewhere" / "python"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\necho "[${KLEPA_INSTANCE-not told}]"\n')
    stub.chmod(0o755)
    agent(home, "klepa.core" if name is None else f"klepa.{name}.core", stub)
    assert run(home, cmd, "service", "status", KLEPA_INSTANCE="other").stdout.strip() == said


def test_a_linked_program_folder_keeps_the_installs_name(home):
    """#466: Klepa/family -> /elsewhere/progs was taken for an install named progs."""
    progs = home / "elsewhere" / "progs"
    progs.mkdir(parents=True)
    klepa_dir(home, None).mkdir(parents=True)
    klepa_dir(home, "family").symlink_to(progs)
    cmd = command(home)
    agent(home, "klepa.family.core", python(home / "a" / "bin" / "python", tag="agent"))
    assert run(home, cmd).stdout.splitlines()[0] == "agent"


def test_a_cdpath_does_not_lead_the_command_astray(home):
    """#466: with CDPATH set, `cd` may go elsewhere, and prints where it went."""
    cmd = command(home)
    python(cmd.parent / "venv-0.3.9" / "bin" / "python")
    trap = home / "trap" / "family"
    trap.mkdir(parents=True)
    out = subprocess.run(
        ["family/klepa"], cwd=cmd.parent.parent, capture_output=True, text=True, timeout=30,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin", "CDPATH": str(home / "trap")},
    )  # fmt: skip
    assert out.stdout.splitlines()[0] == "venv-0.3.9"


def test_trying_a_venv_does_not_eat_the_list_of_the_others(home):
    """#466: the first Python read the rest of the list from its stdin, so the next venv was never tried."""
    cmd = command(home)
    python(cmd.parent / "venv-0.3.9" / "bin" / "python")
    greedy = python(cmd.parent / "venv-0.3.10" / "bin" / "python", works=False)
    greedy.write_text("#!/bin/sh\ncat >/dev/null\nexit 1\n")
    assert run(home, cmd).stdout.splitlines()[0] == "venv-0.3.9"


# ---- `klepa` from anywhere (#464) ------------------------------------------------------------------------------------
def dispatcher(home, *, path=None):
    script = f'set -euo pipefail\nsource "{SCRIPT}"\nwrite_dispatcher\n'
    env = {"HOME": str(home), "PATH": path or "/usr/bin:/bin", "KLEPA_INSTALL_LIB": "1"}
    out = subprocess.run(["/bin/bash", "-c", script], env=env, check=True, capture_output=True, text=True, timeout=30)
    return home / ".local" / "bin" / "klepa", out.stderr


def installs(home, *names):
    for name in names:
        cmd = command(home, name)
        cmd.write_text(f'#!/bin/sh\necho "{name}:"\nfor arg in "$@"; do echo "$arg"; done\n')


@pytest.mark.parametrize(
    ("there", "args", "want"),
    [
        (["test"], ["service", "status"], ["test:", "service", "status"]),  # the only one
        ([None], ["service", "status"], ["None:", "service", "status"]),
        (["family", "test"], ["--instance", "test", "setup", "--from", "x"], ["test:", "setup", "--from", "x"]),
        (["family", "test", None], ["service", "status"], ["family:", "service", "status"]),
        (["family", "test"], ["--instance", "test", "service", "status"], ["test:", "service", "status"]),
        (["family", "test"], ["--instance=test", "a b"], ["test:", "a b"]),
        # a command with an --instance of its own keeps it, and is run by that install's own version
        (["family", "test"], ["upgrade", "--instance", "test"], ["test:", "upgrade", "--instance", "test"]),
        (["family", "test"], ["upgrade", "--instance=test"], ["test:", "upgrade", "--instance=test"]),
        (["family"], ["setup", "--instance", "new"], ["family:", "setup", "--instance", "new"]),
    ],
)
def test_klepa_from_anywhere_runs_the_right_install(home, there, args, want):
    installs(home, *there)
    path, _ = dispatcher(home)
    out = run(home, path, *args)
    assert (out.returncode, out.stderr) == (0, "")
    assert out.stdout.splitlines() == want


@pytest.mark.parametrize(
    ("there", "args", "says"),
    [
        ([], ["service"], "no Klepa is installed"),
        (["test", "trial"], ["service"], "klepa --instance test"),
        (["family"], ["--instance", "nobody", "service"], "no Klepa named 'nobody'"),
        (["family"], ["--instance", "../family", "service"], "no Klepa named '../family'"),
        (["family"], ["--instance", "Family", "service"], "no Klepa named 'Family'"),
        (["family"], ["--instance"], "--instance needs a name"),
    ],
)
def test_klepa_from_anywhere_says_what_it_cannot_run(home, there, args, says):
    installs(home, *there)
    path, _ = dispatcher(home)
    out = run(home, path, *args, LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8")  # where [a-z] may hold capitals
    assert out.returncode == 2
    assert out.stdout == ""
    assert says in out.stderr


def test_with_several_the_unnamed_one_is_named_by_its_path(home):
    installs(home, "test", None)
    path, _ = dispatcher(home)
    assert str(klepa_dir(home, None) / "klepa") in run(home, path, "service").stderr


def test_an_older_installer_never_replaces_a_newer_command(home):
    """The command is the Mac's: a test install of an older release must not take the family's back."""
    path, _ = dispatcher(home)
    mark = next(line for line in path.read_text().splitlines() if line.startswith("# Klepa from anywhere"))
    newer = path.read_text().replace(mark, re.sub(r"\d+", "99", mark, count=1)) + "# newer\n"
    path.write_text(newer)
    dispatcher(home)
    assert path.read_text() == newer


def test_a_program_folder_outside_klepas_names_no_install(home):
    """/elsewhere/progs/klepa typed by its real path said it was an install named progs."""
    root = home / "elsewhere" / "progs"
    script = f'set -euo pipefail\nsource "{SCRIPT}"\nwrite_command "{root}"\n'
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "KLEPA_INSTALL_LIB": "1"}
    subprocess.run(["/bin/bash", "-c", script], env=env, check=True, capture_output=True, timeout=30)
    klepa_dir(home, None).mkdir(parents=True, exist_ok=True)
    stub = root / "venv-0.3.9" / "bin" / "python"
    stub.parent.mkdir(parents=True)
    stub.write_text('#!/bin/sh\n[ "$1" = -I ] || echo "[${KLEPA_INSTANCE-not told}]"\n')
    stub.chmod(0o755)
    assert run(home, root / "klepa", KLEPA_INSTANCE="other").stdout.strip() == "[not told]"


def test_someone_elses_klepa_is_never_replaced(home):
    path = home / ".local" / "bin" / "klepa"
    path.parent.mkdir(parents=True)
    path.write_text("#!/bin/sh\necho mine\n")
    _, said = dispatcher(home)
    assert path.read_text() == "#!/bin/sh\necho mine\n"
    assert "is not Klepa's" in said
    path.unlink()
    path.symlink_to(home / "gone")  # a link, even one that leads nowhere, is the person's too
    dispatcher(home)
    assert path.is_symlink()


def test_the_dispatcher_is_written_anew_and_a_missing_path_is_said_not_changed(home):
    path, said = dispatcher(home)
    assert 'export PATH="$HOME/.local/bin:$PATH"' in said
    assert "~/.zshrc" in said
    path.write_text(path.read_text() + "# an older version\n")
    again, said = dispatcher(home, path=f"/usr/bin:/bin:{path.parent}")
    assert "an older version" not in again.read_text()
    assert said == ""
    assert sorted(entry.name for entry in home.iterdir()) == [".local", "Library"]  # no shell file is touched
    assert [entry.name for entry in path.parent.iterdir()] == ["klepa"]


def test_a_folder_that_cannot_be_written_never_stops_the_install(home):
    (home / ".local").write_text("a file where the folder would be")
    script = f'set -euo pipefail\nsource "{SCRIPT}"\nwrite_dispatcher\necho went on\n'
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "KLEPA_INSTALL_LIB": "1"}
    out = subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert (out.returncode, out.stdout) == (0, "went on\n")
