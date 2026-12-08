"""install.sh, the one start command (installer design, section 4). Its functions are run from a sourced copy
(KLEPA_INSTALL_LIB=1) under a fake HOME whose path has a space, like Application Support's."""

import hashlib
import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest

from klepa_core import __version__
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


def test_an_installed_klepa_is_known_by_its_agent_and_its_venv_by_its_version(home):
    assert bash(home, "installed family").returncode == 1
    assert bash(home, "installed_version family").stdout == ""
    (home / "Library" / "LaunchAgents" / "klepa.family.core.plist").write_text("x")
    assert bash(home, "installed family").returncode == 0
    venv = home / "Library" / "Application Support" / "Klepa" / "family" / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text("#!/bin/bash\necho 0.1.0\n")
    (venv / "python").chmod(0o755)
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
    assert calls[0].startswith(f"venv /fake/uv {root} /fake/src /")  # and the temporary folder
    assert calls[1:] == [f"setup {root}/venv/bin/python test"]


def test_main_defaults_to_family_and_refuses_a_bad_name_or_option(home):
    assert bash(home, MAIN_STUBS + "main", stubs=MAC).returncode == 0
    assert (home / "calls").read_text().splitlines()[-1].endswith(" family")
    bad = bash(home, MAIN_STUBS + "main --instance Bad", stubs=MAC)
    assert bad.returncode == 1
    assert "cannot name a Klepa" in bad.stderr
    bogus = bash(home, MAIN_STUBS + "main --bogus", stubs=MAC)
    assert bogus.returncode == 1
    assert "unknown option" in bogus.stderr


def installed_at(home, name, version):
    (home / "Library" / "LaunchAgents" / f"klepa.{name}.core.plist").write_text("x")
    venv = home / "Library" / "Application Support" / "Klepa" / name / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text(f"#!/bin/bash\necho {version}\n")
    (venv / "python").chmod(0o755)


def test_an_installed_klepa_of_this_version_only_goes_on_with_its_setup(home):
    """Never a reinstall under a running Core: the run goes on with setup (done steps say so) and installs nothing."""
    installed_at(home, "family", __version__)
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 0, out.stderr
    root = home / "Library" / "Application Support" / "Klepa" / "family"
    assert (home / "calls").read_text().splitlines() == [f"setup {root}/venv/bin/python family"]


def test_an_installed_klepa_of_another_version_is_left_alone(home):
    installed_at(home, "family", "0.1.0")
    out = bash(home, MAIN_STUBS + "main --instance family", stubs=MAC)
    assert out.returncode == 1
    assert "installed already (version 0.1.0)" in out.stderr
    assert not (home / "calls").exists()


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
    assert "-m klepa_core setup --instance family" in out.stdout + out.stderr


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
    assert 'sha256sum "klepa-$version.tar.gz" install.sh > SHA256SUMS' in workflow
    assert '"klepa-$version.tar.gz" install.sh SHA256SUMS' in workflow
    assert "needs: check" in workflow  # tests, the lock and main before anything is published
    assert "uv sync --locked" in workflow
    assert "merge-base --is-ancestor HEAD origin/main" in workflow
    assert "grep -qx " not in workflow  # a version's dots are no regex
    text = SCRIPT.read_text()
    assert '"$base/$name.tar.gz"' in text
    assert '"$base/SHA256SUMS"' in text
    assert 'name="klepa-$KLEPA_VERSION"' in text
