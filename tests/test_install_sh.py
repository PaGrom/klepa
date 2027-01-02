"""install.sh, the one start command (installer design, section 4). Its functions are run from a sourced copy
(KLEPA_INSTALL_LIB=1) under a fake HOME whose path has a space, like Application Support's."""

import fcntl
import hashlib
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from klepa_core import __version__, releases
from klepa_core.instance import RESERVED

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "install.sh"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="bash")


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home dir"
    (path / "Library" / "LaunchAgents").mkdir(parents=True)
    return path


def bash(home, body, *, stubs=None, env=None):
    """Run `body` after sourcing install.sh; `stubs` are commands put first on PATH (name -> script body)."""
    bindir = home / ".stubs"
    bindir.mkdir(exist_ok=True)
    for name, text in (stubs or {}).items():
        path = bindir / name
        path.write_text("#!/bin/bash\n" + text + "\n")
        path.chmod(0o755)
    environ = {"HOME": str(home), "PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin", "KLEPA_INSTALL_LIB": "1"}
    script = f'set -euo pipefail\nsource "{SCRIPT}"\n{body}\n'
    return subprocess.run(
        ["/bin/bash", "-c", script],
        env=environ | (env or {}),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        start_new_session=True,  # no controlling terminal: /dev/tty cannot be opened
        timeout=60,
    )


MAC = {"uname": 'case "$1" in -s) echo Darwin;; -m) echo arm64;; esac'}


def test_the_script_installs_the_version_it_ships_with():
    text = SCRIPT.read_text()
    assert re.search(r'^KLEPA_VERSION="([^"]+)"$', text, re.M).group(1) == __version__
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert re.search(r'^version = "([^"]+)"$', pyproject, re.M).group(1) == __version__


def test_the_script_is_plain_ascii_bash_that_parses():
    assert SCRIPT.read_bytes().isascii()
    assert subprocess.run(["/bin/bash", "-n", str(SCRIPT)], capture_output=True).returncode == 0


def test_the_reserved_names_match_cores(home):
    out = bash(home, 'printf "%s\\n" $RESERVED')
    assert set(out.stdout.split()) == set(RESERVED)


@pytest.mark.parametrize(
    ("machine", "asset"), [("arm64", "uv-aarch64-apple-darwin"), ("x86_64", "uv-x86_64-apple-darwin")]
)
def test_the_pinned_uv_matches_the_processor(home, machine, asset):
    out = bash(home, "uv_asset", stubs={"uname": f"echo {machine}"})
    name, digest = out.stdout.split()
    assert name == asset
    assert re.fullmatch(r"[0-9a-f]{64}", digest)


def test_an_unknown_processor_or_system_is_refused(home):
    sparc = bash(home, "uv_asset", stubs={"uname": "echo sparc"})
    assert sparc.returncode == 1
    assert "unknown processor: sparc" in sparc.stderr
    linux = bash(home, "check_mac", stubs={"uname": "echo Linux"})
    assert linux.returncode == 1
    assert "macOS" in linux.stderr


@pytest.mark.parametrize("name", ["family", "test", "f-2", "a" * 16])
def test_good_instance_names(home, name):
    assert bash(home, f"valid_instance '{name}'").returncode == 0


@pytest.mark.parametrize("name", ["", "Family", "1x", "a" * 17, "fa.mily", "fa mily", "venv", "uv", "-x"])
def test_bad_instance_names(home, name):
    assert bash(home, f"valid_instance '{name}'").returncode == 1  # refused, not a missing function (127)


def agent_running(home, name, python):
    data = home / f"data of {name}"
    data.mkdir(exist_ok=True)
    config = home / f"{name}.toml"
    config.write_text(f'[paths]\ndata_dir = "{data}"\n')
    argv = [str(python), "-m", "klepa_core", "run", "--config", str(config)]
    plist = {"Label": f"klepa.{name}.core", "ProgramArguments": argv}
    (home / "Library" / "LaunchAgents" / f"klepa.{name}.core.plist").write_bytes(plistlib.dumps(plist))


def test_an_installed_klepa_is_known_by_its_agent_and_its_version_by_the_agents_python(home):
    """After an upgrade the agent runs venv-<version>, never `venv`: the version is asked of the python it runs."""
    assert bash(home, "installed family").returncode == 1
    assert bash(home, "installed_version family").stdout == ""
    venv = home / "Library" / "Application Support" / "Klepa" / "family" / "venv-0.1.0" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text("#!/bin/bash\necho 0.1.0\n")
    (venv / "python").chmod(0o755)
    agent_running(home, "family", venv / "python")
    assert bash(home, "installed family").returncode == 0
    assert bash(home, "core_python family").stdout.strip() == str(venv / "python")
    assert bash(home, "installed_version family").stdout.strip() == "0.1.0"


def test_a_failed_download_leaves_nothing(home):
    dest = home / "file.bin"
    out = bash(
        home, f'fetch https://example.invalid/x "{dest}"', stubs={"curl": 'echo partial > "${@: -2:1}"; exit 22'}
    )
    assert out.returncode == 1
    assert "could not download" in out.stderr
    assert not dest.exists()
    assert not Path(str(dest) + ".part").exists()


def release_tarball(where: Path, version: str = __version__) -> Path:
    src = where / f"klepa-{version}"
    src.mkdir(parents=True)
    (src / "pyproject.toml").write_text("[project]\n")
    path = where / f"klepa-{version}.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        tar.add(src, arcname=src.name)
    return path


def test_the_release_is_checked_against_its_sums_before_it_is_unpacked(home, tmp_path):
    served = tmp_path / "served"
    tarball = release_tarball(served)
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    curl = f'cp "{served}/$(basename "${{@: -1}}")" "${{@: -2:1}}"'
    work = home / "work"
    work.mkdir()
    (served / "SHA256SUMS").write_text(f"{digest}  {tarball.name}\n")
    good = bash(home, f'get_source "" "{work}"; printf %s "$SRC"', stubs={"curl": curl})
    assert good.returncode == 0, good.stderr
    assert good.stdout == str(work / f"klepa-{__version__}")
    assert digest in good.stderr  # printed, to compare with the release notes
    for leftover in work.iterdir():
        if leftover.is_dir():
            subprocess.run(["rm", "-rf", str(leftover)], check=True)
    (served / "SHA256SUMS").write_text(f"{'0' * 64}  {tarball.name}\n")
    bad = bash(home, f'get_source "" "{work}"', stubs={"curl": curl})
    assert bad.returncode == 1
    assert "SHA-256" in bad.stderr
    assert not (work / f"klepa-{__version__}").exists()  # never unpacked
    (served / "SHA256SUMS").write_text(f"{digest}  some-other-file.tar.gz\n")
    unlisted = bash(home, f'get_source "" "{work}"', stubs={"curl": curl})
    assert unlisted.returncode == 1
    assert "SHA-256" in unlisted.stderr
    assert not (work / f"klepa-{__version__}").exists()


def test_a_tarball_given_by_hand_is_used_and_its_hash_shown(home, tmp_path):
    tarball = release_tarball(tmp_path / "mine")
    work = home / "work"
    work.mkdir()
    out = bash(home, f'get_source "{tarball}" "{work}"', stubs={"curl": "exit 99"})
    assert out.returncode == 0, out.stderr
    assert hashlib.sha256(tarball.read_bytes()).hexdigest() in out.stderr


def test_a_tarball_that_does_not_unpack_stops_the_run(home, tmp_path):
    broken = tmp_path / f"klepa-{__version__}.tar.gz"
    broken.write_bytes(b"not a tarball")
    work = home / "work"
    work.mkdir()
    out = bash(home, f'get_source "{broken}" "{work}"; echo "went on"')
    assert out.returncode == 1
    assert "could not unpack" in out.stderr
    assert "went on" not in out.stdout


def test_uv_with_a_wrong_hash_is_never_kept(home):
    work = home / "work"
    work.mkdir()
    out = bash(home, f'get_uv "{work}"', stubs={**MAC, "curl": 'echo not-uv > "${@: -2:1}"'})
    assert out.returncode == 1
    assert "SHA-256" in out.stderr
    assert not (home / "Library" / "Application Support" / "Klepa" / "uv" / "0.10.2" / "uv").exists()


MAIN_STUBS = """
get_uv() { UV=/fake/uv; }
get_source() { SRC=/fake/src; }
make_venv() { echo "venv $*" >> "$HOME/calls"; }
run_setup() { echo "setup $*" >> "$HOME/calls"; }
"""


def test_main_installs_and_runs_setup_for_the_instance(home):
    out = bash(home, MAIN_STUBS + "main --instance test", stubs=MAC)
    assert out.returncode == 0, out.stderr
    root = home / "Library" / "Application Support" / "Klepa" / "test"
    calls = (home / "calls").read_text().splitlines()
    venv = f"{root}/venv-{__version__}"
    assert calls[0].startswith(f"venv /fake/uv {root} /fake/src /")  # and the temporary folder
    assert calls[0].endswith(f" {venv}")
    assert calls[1:] == [f"setup {venv}/bin/python test"]


def test_main_defaults_to_family_and_refuses_a_bad_name_or_option(home):
    assert bash(home, MAIN_STUBS + "main", stubs=MAC).returncode == 0
    assert (home / "calls").read_text().splitlines()[-1].endswith(" family")
    bad = bash(home, MAIN_STUBS + "main --instance Bad", stubs=MAC)
    assert bad.returncode == 1
    assert "cannot name a Klepa" in bad.stderr
    bogus = bash(home, MAIN_STUBS + "main --bogus", stubs=MAC)
    assert bogus.returncode == 1
    assert "unknown option" in bogus.stderr


# what `klepa_core upgrade` does first: it takes the lock, which install.sh must have let go by then
LOCK_FREE = 'import fcntl, sys; fcntl.flock(open(sys.argv[1], "a"), fcntl.LOCK_EX | fcntl.LOCK_NB)'


def installed_at(home, name, version):
    venv = home / "Library" / "Application Support" / "Klepa" / name / f"venv-{version}" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text(
        # only an isolated ask (-I) is answered: a folder holding klepa_core must not answer for the agent's venv
        f"""#!/bin/bash
case "$1 $2 $3" in
"-I -c import klepa_core"*) echo {version} ;;
"-I -c "*) exec "{sys.executable}" "$@" ;; # the lock: a real python does it
*) "{sys.executable}" -c '{LOCK_FREE}' "$HOME/data of family/upgrade.lock" && echo "python $*" >> "$HOME/calls" ;;
esac
"""
    )
    (venv / "python").chmod(0o755)
    agent_running(home, name, venv / "python")
    return venv / "python"


def test_an_installed_klepa_of_this_version_only_goes_on_with_its_setup(home):
    """Never a reinstall under a running Core: the run goes on with setup (done steps say so) and installs nothing."""
    python = installed_at(home, "family", __version__)
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 0, out.stderr
    assert (home / "calls").read_text().splitlines() == [f"setup {python} family"]


def test_an_older_install_is_handed_to_the_upgrade(home):
    """The new version's venv is built beside the old one, then its own `upgrade` switches, checks and rolls back."""
    installed_at(home, "family", "0.1.0")
    new = installed_at(home, "other", __version__)  # stands in for the venv make_venv builds
    venv = home / "Library" / "Application Support" / "Klepa" / "family" / f"venv-{__version__}"
    venv.parent.mkdir(parents=True, exist_ok=True)
    new.parent.parent.rename(venv)
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 0, out.stderr
    calls = (home / "calls").read_text().splitlines()
    assert calls[0].endswith(f" {venv}")
    assert calls[1:] == [f"python -m klepa_core upgrade --instance family --to {__version__} --venv {venv}"]


def test_an_upgrade_that_runs_already_stops_a_second_one_before_it_builds(home):
    """#190: the owner's press and install.sh at the Mac built into one venv folder at the same time."""
    installed_at(home, "family", "0.1.0")
    with (home / "data of family" / "upgrade.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 1
    assert "an upgrade of the Klepa named 'family' is running already" in out.stderr
    assert not (home / "calls").exists()


def test_two_runs_at_once_build_once(home):
    installed_at(home, "family", "0.1.0")
    slow = MAIN_STUBS + 'make_venv() { echo "venv $5" >> "$HOME/calls"; sleep 5; exit 3; }\nmain --instance family'
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(bash, home, slow, stubs=MAC)
        deadline = time.monotonic() + 20
        while not (home / "calls").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        second = bash(home, slow)
        assert not first.done()
    assert second.returncode == 1
    assert "running already" in second.stderr
    assert len((home / "calls").read_text().splitlines()) == 1


def test_an_upgrade_that_ended_while_this_one_asked_is_not_done_again(home):
    """The version is read again under the lock: another run may have ended just before. Setup asks a person, so it
    must not hold the lock meanwhile."""
    installed_at(home, "family", "0.1.0")
    python = installed_at(home, "family", __version__)  # the agent names it once the other run has switched
    old = python.parents[2] / "venv-0.1.0" / "bin" / "python"
    agent_running(home, "family", old)
    switch = f"""
eval "$(declare -f hold_upgrades | sed '1s/hold_upgrades/really_hold/')"
hold_upgrades() {{ really_hold "$@"; sed -i.bak 's/venv-0.1.0/venv-{__version__}/' "$PLIST"; }}
run_setup() {{
    "{sys.executable}" -c '{LOCK_FREE}' "$HOME/data of family/upgrade.lock" && echo "setup $*" >> "$HOME/calls"
}}
main --instance family"""
    plist = home / "Library" / "LaunchAgents" / "klepa.family.core.plist"
    out = bash(home, MAIN_STUBS + switch, stubs=MAC, env={"PLIST": str(plist)})
    assert out.returncode == 0, out.stderr
    assert (home / "calls").read_text().splitlines() == [f"setup {python} family"]


def test_an_install_whose_data_folder_cannot_be_told_is_left_alone(home):
    installed_at(home, "family", "0.1.0")
    (home / "family.toml").unlink()
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 1
    assert "data folder" in out.stderr
    assert not (home / "calls").exists()


def test_the_build_for_cores_own_upgrade_takes_no_lock(home, tmp_path):
    """Core's upgrade holds the lock while it runs install.sh --build-venv: asking for it again would refuse."""
    installed_at(home, "family", "0.1.0")
    with (home / "data of family" / "upgrade.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        root = home / "Library" / "Application Support" / "Klepa" / "family"
        out = bash(home, MAIN_STUBS + f'main --root "{root}" --build-venv', stubs=MAC)
    assert out.returncode == 0, out.stderr


def test_a_newer_install_is_refused(home):
    installed_at(home, "family", "99.0.0")
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 1
    assert f"is newer (99.0.0) than this installer ({__version__})" in out.stderr
    assert not (home / "Library/Application Support/Klepa/family/klepa").exists()  # nor is its command made older
    assert not (home / "calls").exists()


def test_an_install_whose_version_cannot_be_told_is_left_alone(home):
    agent_running(home, "family", home / "gone" / "python")
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 1
    assert "cannot tell" in out.stderr
    assert not (home / "calls").exists()


def test_build_venv_prints_the_python_and_runs_no_setup(home, tmp_path):
    root = tmp_path / "some root"
    out = bash(home, MAIN_STUBS + f'main --root "{root}" --build-venv', stubs=MAC)
    assert out.returncode == 0, out.stderr
    calls = (home / "calls").read_text().splitlines()
    assert calls == [calls[0]]
    assert calls[0].startswith(f"venv /fake/uv {root} /fake/src /")
    assert calls[0].endswith(f" {root}/venv-{__version__}")
    assert out.stdout.splitlines()[-1] == f"{root}/venv-{__version__}/bin/python"


def test_root_is_only_for_build_venv(home, tmp_path):
    out = bash(home, MAIN_STUBS + f'main --root "{tmp_path}"', stubs=MAC)
    assert out.returncode == 1
    assert "--root goes with --build-venv" in out.stderr


def test_the_build_tools_are_pinned_by_hash():
    lines = (ROOT / "build-requirements.txt").read_text().splitlines()
    pins = [line.split("==")[0] for line in lines if "==" in line]
    assert "hatchling" in pins
    assert all("==" in line or line.strip().startswith("--hash=sha256:") or not line.strip() for line in lines)
    assert sum("--hash=sha256:" in line for line in lines) >= len(pins)
    assert 'requires = ["hatchling"]' in (ROOT / "pyproject.toml").read_text()


def test_without_a_terminal_setup_is_not_started_and_its_command_is_shown(home):
    python = home / "py"
    python.write_text('#!/bin/bash\necho "ran $*" >> "$HOME/ran"\n')
    python.chmod(0o755)
    out = bash(home, f'run_setup "{python}" family')
    assert out.returncode == 0
    assert not (home / "ran").exists()
    command = home / "Library" / "Application Support" / "Klepa" / "family" / "klepa"
    assert f"'{command}' setup --instance family" in out.stdout + out.stderr


def test_help_works_when_the_script_comes_through_a_pipe(home):
    out = subprocess.run(
        ["/bin/bash", "-s", "--", "--help"], input=SCRIPT.read_text(), capture_output=True, text=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, timeout=30,
    )  # fmt: skip
    assert out.returncode == 0
    assert "--instance NAME" in out.stderr
    assert __version__ in out.stderr


def test_the_release_publishes_what_install_sh_downloads():
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert 'tags: ["v*"]' in workflow
    assert 'git archive --prefix="klepa-$version/" -o "klepa-$version.tar.gz"' in workflow
    assert 'sha256sum "klepa-$version.tar.gz" install.sh CHANGELOG.md > SHA256SUMS' in workflow
    assert '"klepa-$version.tar.gz" install.sh CHANGELOG.md SHA256SUMS' in workflow
    assert "needs: check" in workflow  # tests, the lock and main before anything is published
    assert "uv sync --locked" in workflow
    assert "merge-base --is-ancestor HEAD origin/main" in workflow
    assert "grep -qx " not in workflow  # a version's dots are no regex
    assert 'changelog_part.py "$version" > new.md' in workflow
    text = SCRIPT.read_text()
    assert '"$base/$name.tar.gz"' in text
    assert '"$base/SHA256SUMS"' in text
    assert 'name="klepa-$KLEPA_VERSION"' in text


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="the release is built on Linux")
def test_the_release_has_a_sum_for_the_changelog_as_it_is_read_later(tmp_path):
    """The step itself, in a small repository: the card of a new version (#1267) reads the file by this sum."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    step = workflow.partition("name: Build the assets\n        run: |\n")[2].partition("\n      - name:")[0]
    (tmp_path / "install.sh").write_text("echo\n")
    (tmp_path / "CHANGELOG.md").write_bytes((ROOT / "CHANGELOG.md").read_bytes())
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    for command in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "x"]):
        subprocess.run([*git, *command], cwd=tmp_path, check=True)
    env = {**os.environ, "TAG": "v9.9.9"}
    subprocess.run(["bash", "-e", "-c", textwrap.dedent(step)], cwd=tmp_path, env=env, check=True, capture_output=True)
    found = releases.sums((tmp_path / "SHA256SUMS").read_text())
    assert set(found) == {"klepa-9.9.9.tar.gz", "install.sh", "CHANGELOG.md"}
    assert found["CHANGELOG.md"] == hashlib.sha256((ROOT / "CHANGELOG.md").read_bytes()).hexdigest()


def test_the_agents_python_is_read_without_macos_tools(home):
    """The agent's plist is read with awk and sed (CI runs these tests on Linux too); XML escapes are undone."""
    python = home / "a & <b>" / "venv-0.1.0" / "bin" / "python"
    agent_running(home, "family", python)
    out = bash(home, "core_python family")
    assert out.stdout.strip() == str(python)
    assert "PlistBuddy" not in SCRIPT.read_text()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS: script(1) and the kqueue the questions run on")
def test_under_curl_pipe_bash_setup_gets_the_terminal_itself(home):
    """Under `curl | bash` the questions read the terminal. Not through /dev/tty: on macOS the question library's
    event loop sees /dev/tty at its end at once (EOFError at the first question, found in the family trial)."""
    python = home / "py"
    python.write_text('#!/bin/bash\ntty > "$HOME/ran"\n')
    python.chmod(0o755)
    body = f'set -euo pipefail\\nsource "{SCRIPT}"\\nrun_setup "{python}" family'
    out = subprocess.run(  # a terminal (script's pty), and the script's own stdin a pipe, as under curl | bash
        ["/usr/bin/script", "-q", "/dev/null", "/bin/bash", "-c", f"printf '{body}' | /bin/bash -s"],
        env={"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "KLEPA_INSTALL_LIB": "1"},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert out.returncode == 0, out.stdout + out.stderr
    assert re.fullmatch(r"/dev/tty[sp]?\w+\n", (home / "ran").read_text())


# ---- the install's own command (#242) --------------------------------------------------------------------------------
def test_install_writes_the_command(home):
    assert bash(home, MAIN_STUBS + "main --instance test", stubs=MAC).returncode == 0
    command = home / "Library" / "Application Support" / "Klepa" / "test" / "klepa"
    assert command.read_text().startswith("#!/bin/sh\n")
    assert os.access(command, os.X_OK)


@pytest.mark.parametrize("named", [True, False])
def test_build_venv_without_an_instance_writes_the_command_and_prints_one_line(home, named):
    klepa = home / "Library" / "Application Support" / "Klepa"
    root = klepa / "rehearsal" if named else klepa
    out = bash(home, MAIN_STUBS + f'main --root "{root}" --build-venv', stubs=MAC)
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == [f"{root}/venv-{__version__}/bin/python"]
    assert os.access(root / "klepa", os.X_OK)


def test_the_same_version_writes_the_command_too(home):
    installed_at(home, "family", __version__)
    assert bash(home, MAIN_STUBS + "main --instance family", stubs=MAC).returncode == 0
    assert (home / "Library" / "Application Support" / "Klepa" / "family" / "klepa").exists()


def test_klepa_is_reserved(home):
    out = bash(home, MAIN_STUBS + "main --instance klepa", stubs=MAC)
    assert out.returncode == 1
    assert "cannot name a Klepa" in out.stderr


@pytest.mark.parametrize("version", ["0.1.0", __version__, None])
def test_every_run_for_an_install_puts_klepa_on_the_path(home, version):
    """#464: a new install, an upgrade, and the same version run again."""
    if version is not None:
        installed_at(home, "family", version)
    if version == "0.1.0":
        new = installed_at(home, "other", __version__)
        new.parent.parent.rename(home / "Library" / "Application Support" / "Klepa" / "family" / f"venv-{__version__}")
        agent_running(home, "family", home / "Library/Application Support/Klepa/family/venv-0.1.0/bin/python")
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 0, out.stderr
    assert (home / ".local" / "bin" / "klepa").exists()


def test_cores_own_upgrade_writes_the_dispatcher_only_for_a_program_folder(home, tmp_path):
    out = bash(home, MAIN_STUBS + f'main --root "{tmp_path / "elsewhere"}" --build-venv', stubs=MAC)
    assert out.returncode == 0, out.stderr
    assert not (home / ".local").exists()
    root = home / "Library" / "Application Support" / "Klepa"
    for folder in (root / "family", root):
        out = bash(home, MAIN_STUBS + f'rm -rf "$HOME/.local"; main --root "{folder}" --build-venv', stubs=MAC)
        assert out.returncode == 0, out.stderr
        assert (home / ".local" / "bin" / "klepa").exists(), folder
        assert ".zshrc" not in out.stderr  # nobody reads it there


def test_the_command_a_stuck_install_is_sent_to_is_there(home):
    """#466: the hint named `<root>/klepa` before anything had written it."""
    agent_running(home, "family", home / "gone" / "python")
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    command = home / "Library" / "Application Support" / "Klepa" / "family" / "klepa"
    assert f"'{command}' service status" in out.stderr
    assert command.exists()
