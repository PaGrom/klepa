#!/bin/bash
# Klepa's installer: the one start command (docs/setup.md).
#
#   curl -fsSL https://github.com/PaGrom/klepa/releases/latest/download/install.sh | bash -s -- --instance family
#
# It checks the Mac, gets a pinned uv, downloads this release of Klepa and checks it against the release's
# SHA256SUMS, makes this Klepa's own Python and venv under ~/Library/Application Support/Klepa/<instance>, installs
# the locked dependencies and Core (built with hash-pinned build tools), and starts `klepa_core setup`, which asks the
# rest. No sudo; nothing outside that folder and a temporary one; the shell's own files are not touched. A run that
# stopped goes on when run again; a Klepa installed already is left as it is (upgrading is another command).
#
# Options:
#   --instance NAME   this Klepa's name (default: family)
#   --source FILE     a release tarball downloaded by hand (its SHA-256 is shown, to compare with the release notes)

set -euo pipefail

KLEPA_VERSION="0.2.0"
KLEPA_REPO="PaGrom/klepa"
UV_VERSION="0.10.2"
UV_SHA256_AARCH64="3828b2de196687f60e9d199aea8b504299629300831eea0935ff3fe339903d0a"
UV_SHA256_X86_64="3cdbd038333cfe861ce04f3d91678547bf2e726224acf5f42d3f0affa6740e19"
# Folders of Klepa's own programs: an instance named like one of them would share it (instance.RESERVED).
RESERVED="openclaw botapi tessdata python venv models uv"

say() { printf '%s\n' "$*" >&2; }
die() {
    printf 'klepa install: %s\n' "$*" >&2
    exit 1
}

programs_home() { printf '%s' "$HOME/Library/Application Support/Klepa"; }

check_mac() {
    [ "$(uname -s)" = Darwin ] || die "Klepa runs on macOS only"
}

uv_asset() { # the pinned uv for this processor: "<asset> <sha256>"
    case "$(uname -m)" in
    arm64 | aarch64) printf '%s %s\n' uv-aarch64-apple-darwin "$UV_SHA256_AARCH64" ;;
    x86_64) printf '%s %s\n' uv-x86_64-apple-darwin "$UV_SHA256_X86_64" ;;
    *) die "unknown processor: $(uname -m)" ;;
    esac
}

valid_instance() { # a lowercase letter, then up to 15 lowercase letters, digits or '-'; not a program folder
    local LC_ALL=C name=$1 reserved
    case "$name" in "" | *[!a-z0-9-]*) return 1 ;; esac
    case "$name" in [a-z]*) ;; *) return 1 ;; esac
    [ ${#name} -le 16 ] || return 1
    for reserved in $RESERVED; do
        [ "$name" != "$reserved" ] || return 1
    done
}

installed() { # Core's launchd agent for this name exists
    [ -e "$HOME/Library/LaunchAgents/klepa.$1.core.plist" ]
}

installed_version() { # the Klepa version in this instance's venv, or nothing
    "$(programs_home)/$1/venv/bin/python" -c 'import klepa_core; print(klepa_core.__version__)' </dev/null 2>/dev/null ||
        true
}

sha256_of() { shasum -a 256 "$1" | awk '{print $1}'; }

fetch() { # url dest; a broken download never stays at dest
    local part="$2.part"
    rm -f "$part"
    if ! curl -fsSL --proto '=https' --tlsv1.2 -o "$part" "$1" </dev/null; then
        rm -f "$part"
        die "could not download $1"
    fi
    mv "$part" "$2"
}

# get_uv and get_source set UV and SRC rather than print them: called in $(...), bash 3.2 would run them without -e.

get_uv() { # workdir: UV, the pinned uv, downloaded and checked once for all of this Mac's Klepas
    local work=$1 pair asset sum dir
    pair=$(uv_asset) || exit 1
    asset=${pair%% *}
    sum=${pair#* }
    dir="$(programs_home)/uv/$UV_VERSION"
    UV="$dir/uv"
    [ ! -x "$UV" ] || return 0
    say "Getting uv $UV_VERSION"
    fetch "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$asset.tar.gz" "$work/uv.tar.gz"
    [ "$(sha256_of "$work/uv.tar.gz")" = "$sum" ] || die "uv's download does not match its pinned SHA-256"
    tar -xzf "$work/uv.tar.gz" -C "$work" || die "could not unpack uv"
    mkdir -p "$dir" || die "could not make $dir"
    mv "$work/$asset/uv" "$dir/uv.part" && mv "$dir/uv.part" "$UV" || die "could not put uv into $dir"
}

get_source() { # tarball-or-empty workdir: SRC, the unpacked source folder
    local given=$1 work=$2 name="klepa-$KLEPA_VERSION" tarball want base
    if [ -n "$given" ]; then
        [ -f "$given" ] || die "no such file: $given"
        tarball=$given
    else
        base="https://github.com/$KLEPA_REPO/releases/download/v$KLEPA_VERSION"
        say "Getting Klepa $KLEPA_VERSION"
        fetch "$base/$name.tar.gz" "$work/$name.tar.gz"
        fetch "$base/SHA256SUMS" "$work/SHA256SUMS"
        want=$(awk -v file="$name.tar.gz" '$2 == file {print $1}' "$work/SHA256SUMS")
        if [ -z "$want" ] || [ "$(sha256_of "$work/$name.tar.gz")" != "$want" ]; then
            die "Klepa's download does not match the release's SHA-256"
        fi
        tarball="$work/$name.tar.gz"
    fi
    say "Klepa $KLEPA_VERSION, SHA-256 $(sha256_of "$tarball") (the release notes list it too)"
    tar -xzf "$tarball" -C "$work" || die "could not unpack $tarball"
    [ -f "$work/$name/pyproject.toml" ] || die "the tarball has no $name folder"
    SRC="$work/$name"
}

make_venv() { # uv root src work: this Klepa's own Python, its venv, the locked dependencies and Core
    local uv=$1 root=$2 src=$3 work=$4 python wheel
    mkdir -p "$root"
    chmod 700 "$root"
    say "Installing Python 3.13 and Klepa into $root"
    # --no-bin: no python3.13 link in ~/.local/bin, which is outside Klepa's folder and shared by every install
    UV_PYTHON_INSTALL_DIR="$root/python" "$uv" python install --no-bin 3.13 </dev/null >&2
    python=$(UV_PYTHON_INSTALL_DIR="$root/python" "$uv" python find --python-preference only-managed 3.13 </dev/null)
    [ -n "$python" ] || die "Python 3.13 was not installed"
    if ! "$root/venv/bin/python" -c '' </dev/null 2>/dev/null; then # missing, or left broken by a stopped run
        "$uv" venv --clear --python "$python" "$root/venv" </dev/null >&2
    fi
    (cd "$src" && "$uv" export --frozen --no-dev --extra setup --extra processing --no-emit-project \
        -o requirements.txt </dev/null >/dev/null)
    "$uv" pip install --python "$root/venv/bin/python" --require-hashes -r "$src/requirements.txt" </dev/null >&2
    # Core's wheel, built by hash-pinned build tools in a throwaway venv: nothing unpinned runs
    "$uv" venv --python "$python" "$work/build" </dev/null >&2
    "$uv" pip install --python "$work/build/bin/python" --require-hashes -r "$src/build-requirements.txt" </dev/null >&2
    "$uv" build --wheel --no-build-isolation --python "$work/build/bin/python" -o "$work/dist" "$src" </dev/null >&2
    wheel=$(ls "$work/dist"/klepa_engine-*.whl)
    "$uv" pip install --python "$root/venv/bin/python" --no-deps --reinstall "$wheel" </dev/null >&2
}

run_setup() { # python instance: the questions need a terminal; under `curl | bash` that is /dev/tty
    local python=$1 instance=$2
    if [ -t 0 ]; then
        "$python" -m klepa_core setup --instance "$instance"
    elif (: </dev/tty) 2>/dev/null; then
        "$python" -m klepa_core setup --instance "$instance" </dev/tty
    else
        say "Klepa is installed. Its questions need a terminal: run"
        say "  \"$python\" -m klepa_core setup --instance $instance"
    fi
}

main() {
    local instance=family source="" root work have
    while [ $# -gt 0 ]; do
        case "$1" in
        --instance)
            [ $# -ge 2 ] || die "--instance needs a name"
            instance=$2
            shift 2
            ;;
        --source)
            [ $# -ge 2 ] || die "--source needs a file"
            source=$2
            shift 2
            ;;
        -h | --help)
            say "usage: install.sh [--instance NAME] [--source FILE]  (Klepa $KLEPA_VERSION)"
            say "  --instance NAME   this Klepa's name (default: family)"
            say "  --source FILE     a release tarball downloaded by hand"
            return 0
            ;;
        *) die "unknown option: $1" ;;
        esac
    done
    check_mac
    valid_instance "$instance" || die "'$instance' cannot name a Klepa: a lowercase letter, then up to 15 lowercase \
letters, digits or '-' (not $RESERVED)"
    root="$(programs_home)/$instance"
    if installed "$instance"; then # never reinstalled under a running Core: its setup goes on, or nothing
        have=$(installed_version "$instance")
        if [ "$have" != "$KLEPA_VERSION" ]; then
            die "a Klepa named '$instance' is installed already (version ${have:-unknown}); choose another name with \
--instance, or upgrade it"
        fi
        run_setup "$root/venv/bin/python" "$instance"
        return
    fi
    work=$(mktemp -d)
    # shellcheck disable=SC2064  # the folder is known now
    trap "rm -rf '$work'" EXIT
    export UV_CACHE_DIR="$work/cache" UV_NO_CONFIG=1
    get_uv "$work"
    get_source "$source" "$work"
    make_venv "$UV" "$root" "$SRC" "$work"
    run_setup "$root/venv/bin/python" "$instance"
}

[ -n "${KLEPA_INSTALL_LIB:-}" ] || main "$@"
