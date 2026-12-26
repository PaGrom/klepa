#!/bin/bash
# Klepa's installer: the one start command (docs/setup.md).
#
#   curl -fsSL https://github.com/PaGrom/klepa/releases/latest/download/install.sh | bash -s -- --instance family
#
# It checks the Mac, gets a pinned uv, downloads this release of Klepa and checks it against the release's
# SHA256SUMS, makes this Klepa's own Python and a venv for this version under
# ~/Library/Application Support/Klepa/<instance>, installs the locked dependencies and Core (built with hash-pinned
# build tools), and starts `klepa_core setup`, which asks the rest. No sudo; nothing outside that folder and a
# temporary one but `~/.local/bin/klepa`, which runs a Klepa's command from anywhere (another program's file of that
# name is left alone); the shell's own files are not touched. A run that stopped goes on when run again. A Klepa
# installed already goes on with its setup when it is this version, and is upgraded (`klepa_core upgrade`) when it is older.
#
# Options:
#   --instance NAME   this Klepa's name (default: family)
#   --source FILE     a release tarball downloaded by hand (its SHA-256 is shown, to compare with the release notes)

set -euo pipefail

KLEPA_VERSION="0.3.100"
KLEPA_REPO="PaGrom/klepa"
UV_VERSION="0.10.2"
UV_SHA256_AARCH64="3828b2de196687f60e9d199aea8b504299629300831eea0935ff3fe339903d0a"
UV_SHA256_X86_64="3cdbd038333cfe861ce04f3d91678547bf2e726224acf5f42d3f0affa6740e19"
# Folders of Klepa's own programs: an instance named like one of them would share it (instance.RESERVED).
RESERVED="openclaw botapi tessdata python venv models uv klepa"

say() { printf '%s\n' "$*" >&2; }
die() {
    printf 'klepa install: %s\n' "$*" >&2
    exit 1
}

programs_home() { printf '%s' "$HOME/Library/Application Support/Klepa"; }

quote() { # a word for a shell line to paste: single quotes, an inner one closed and reopened
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

write_command() { # root: <root>/klepa, the install's own command (#242); it finds its install by its folder
    local root=$1
    mkdir -p "$root"
    cat >"$root/klepa.new" <<'KLEPA_COMMAND'
#!/bin/sh
# Klepa's command for the install in this folder (written by install.sh): the Python its agent runs, else the
# newest venv here that imports klepa_core. Link it nowhere: an alias keeps the folder it is found by.
dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd) || exit 1
real=$(cd "$dir" && pwd -P)
home=$(cd "$HOME/Library/Application Support/Klepa" 2>/dev/null && pwd -P)
unset KLEPA_INSTANCE # whose command this is: the Python below may lie in another folder
if [ "$real" = "$home" ]; then
    export KLEPA_INSTANCE=""
    label=klepa.core
elif [ "$(cd "$(dirname "$dir")" && pwd -P)" = "$home" ]; then # its name there, even if it is a link elsewhere
    export KLEPA_INSTANCE="$(basename "$dir")"
    label="klepa.$KLEPA_INSTANCE.core"
else # not in Klepa's folder: no install's name
    dir=$real label="klepa.$(basename "$real").core"
fi
plist="$HOME/Library/LaunchAgents/$label.plist"
python=""
if [ -f "$plist" ]; then # the XML plistlib writes: the first <string> after <key>ProgramArguments</key>
    python=$(awk '/<key>ProgramArguments<\/key>/ { found = 1; next }
        found && /<string>/ { sub(/.*<string>/, ""); sub(/<\/string>.*/, ""); print; exit }' "$plist" |
        sed -e 's/&lt;/</g' -e 's/&gt;/>/g' -e 's/&amp;/\&/g')
    [ -x "$python" ] || python=""
fi
if [ -z "$python" ]; then
    candidates=$(
        ls -d "$dir"/venv-* 2>/dev/null | sort -V -r
        [ -d "$dir/venv" ] && printf '%s\n' "$dir/venv"
    )
    while IFS= read -r venv; do
        [ -n "$venv" ] || continue
        if "$venv/bin/python" -I -c 'import klepa_core' </dev/null >/dev/null 2>&1; then
            python="$venv/bin/python"
            break
        fi
    done <<CANDIDATES
$candidates
CANDIDATES
fi
if [ -z "$python" ]; then
    echo "klepa: no working Klepa program in $dir" >&2
    exit 1
fi
exec "$python" -m klepa_core "$@"
KLEPA_COMMAND
    chmod 755 "$root/klepa.new"
    mv -f "$root/klepa.new" "$root/klepa"
}

write_dispatcher() { # ~/.local/bin/klepa: a Klepa's command from anywhere (#464). It never stops the run
    local bin="$HOME/.local/bin" path="$HOME/.local/bin/klepa" new have
    if [ -L "$path" ] || { [ -e "$path" ] && ! grep -q '^# Klepa from anywhere' "$path" 2>/dev/null; }; then
        say "$path is not Klepa's: left as it is"
        return 0
    fi
    # one command for the Mac: an older release never takes a newer one's back (raise the number with its text)
    have=$(sed -n 's/^# Klepa from anywhere, \([0-9][0-9]*\) .*/\1/p' "$path" 2>/dev/null | head -n 1) || have=""
    [ "${have:-0}" -le 1 ] || return 0
    new="$path.new.$$"
    if ! { mkdir -p "$bin" && cat >"$new" && chmod 755 "$new" && mv -f "$new" "$path"; } 2>/dev/null <<'KLEPA_ANYWHERE'
#!/bin/sh
# Klepa from anywhere, 1 (written by install.sh, and written anew by it): runs the command of the only Klepa on this
# Mac, or of the one named family when there are several. `klepa --instance NAME ...` runs another's.
home="$HOME/Library/Application Support/Klepa"
fail() {
    echo "klepa: $1" >&2
    exit 2
}
letters=abcdefghijklmnopqrstuvwxyz0123456789- # not a-z: in some languages of a Mac that holds capitals too
has() { [ -f "$home/$1/klepa" ] && [ -x "$home/$1/klepa" ]; }

name=""
case "${1:-}" in
--instance)
    [ $# -ge 2 ] || fail "--instance needs a name"
    name=$2
    shift 2
    ;;
--instance=*)
    name=${1#--instance=}
    shift
    ;;
*) # an --instance further on is the command's own; it stays, and that Klepa's own version runs it
    last="" own=""
    for word in "$@"; do
        case "$word" in --instance=*) last=--instance word=${word#--instance=} ;; esac
        case "$word" in "" | *[!"$letters"]*) ;; *) if [ "$last" = --instance ] && has "$word"; then own=$word; fi ;; esac
        last=$word
    done
    [ -z "$own" ] || exec "$home/$own/klepa" "$@"
    all="" count=0
    for path in "$home/klepa" "$home"/*/klepa; do
        [ -f "$path" ] && [ -x "$path" ] || continue
        count=$((count + 1)) only=$path
        if [ "$path" = "$home/klepa" ]; then
            all="$all
  '$path' ... (the unnamed one)"
        else
            all="$all
  klepa --instance $(basename "$(dirname "$path")") ..."
        fi
    done
    [ "$count" -gt 0 ] || fail "no Klepa is installed here"
    [ "$count" -eq 1 ] || ! has family || only="$home/family/klepa"
    [ "$count" -eq 1 ] || has family || fail "several Klepas are here; say which:$all"
    exec "$only" "$@"
    ;;
esac
case "$name" in "" | *[!"$letters"]*) fail "no Klepa named '$name' is installed here" ;; esac
has "$name" || fail "no Klepa named '$name' is installed here"
exec "$home/$name/klepa" "$@"
KLEPA_ANYWHERE
    then
        rm -f "$new" 2>/dev/null || true
        say "could not write $path; Klepa's command is still in its own folder"
        return 0
    fi
    case ":$PATH:" in *":$bin:"*) return 0 ;; esac
    [ "${1:-}" != quiet ] || return 0
    say "To type just klepa, add this line to ~/.zshrc and open a new Terminal window:"
    say '  export PATH="$HOME/.local/bin:$PATH"'
}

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

core_python() { # the python Core's agent runs: the venv of the version installed now
    # The agent is the XML plistlib writes: the first <string> after <key>ProgramArguments</key>
    local plist="$HOME/Library/LaunchAgents/klepa.$1.core.plist"
    [ -f "$plist" ] || return 0
    awk '/<key>ProgramArguments<\/key>/ { found = 1; next }
        found && /<string>/ { sub(/.*<string>/, ""); sub(/<\/string>.*/, ""); print; exit }' "$plist" |
        sed -e 's/&lt;/</g' -e 's/&gt;/>/g' -e 's/&amp;/\&/g'
}

installed_version() { # the Klepa version Core's agent runs, or nothing
    local python
    python=$(core_python "$1")
    [ -n "$python" ] || return 0
    "$python" -I -c 'import klepa_core; print(klepa_core.__version__)' </dev/null 2>/dev/null || true
}

data_dir() { # python instance: the data folder the installed Klepa's config names, or nothing
    "$1" -I -c 'import os, plistlib, sys, tomllib
argv = plistlib.load(open(sys.argv[1], "rb"))["ProgramArguments"]
config = tomllib.load(open(argv[argv.index("--config") + 1], "rb"))
print(os.path.expanduser(config["paths"]["data_dir"]))' "$HOME/Library/LaunchAgents/klepa.$2.core.plist" \
        </dev/null 2>/dev/null || true
}

hold_upgrades() { # python instance: this Klepa's upgrade.lock, held on fd 9 while the venv is built (#190)
    # The lock belongs to the open file, not to the python that takes it: it lasts until this shell closes fd 9.
    local dir
    dir=$(data_dir "$1" "$2")
    [ -d "$dir" ] || die "cannot tell the data folder of the Klepa named '$2'; nothing was changed"
    (umask 077 && : >>"$dir/upgrade.lock") || die "could not write $dir/upgrade.lock"
    exec 9>>"$dir/upgrade.lock"
    "$1" -I -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' </dev/null 2>/dev/null ||
        die "an upgrade of the Klepa named '$2' is running already: see $dir/logs/upgrade.log"
}

older() { # a b: version a comes before version b
    [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n 1)" = "$1" ]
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

make_venv() { # uv root src work venv: this Klepa's own Python, a venv for this version, its dependencies and Core
    local uv=$1 root=$2 src=$3 work=$4 venv=$5 python wheel
    mkdir -p "$root"
    chmod 700 "$root"
    say "Installing Python 3.13 and Klepa into $root"
    # --no-bin: no python3.13 link in ~/.local/bin, which is outside Klepa's folder and shared by every install
    UV_PYTHON_INSTALL_DIR="$root/python" "$uv" python install --no-bin 3.13 </dev/null >&2
    python=$(UV_PYTHON_INSTALL_DIR="$root/python" "$uv" python find --python-preference only-managed 3.13 </dev/null)
    [ -n "$python" ] || die "Python 3.13 was not installed"
    if ! "$venv/bin/python" -c '' </dev/null 2>/dev/null; then # missing, or left broken by a stopped run
        "$uv" venv --clear --python "$python" "$venv" </dev/null >&2
    fi
    (cd "$src" && "$uv" export --frozen --no-dev --extra setup --extra processing --no-emit-project \
        -o requirements.txt </dev/null >/dev/null)
    "$uv" pip install --python "$venv/bin/python" --require-hashes -r "$src/requirements.txt" </dev/null >&2
    # Core's wheel, built by hash-pinned build tools in a throwaway venv: nothing unpinned runs
    "$uv" venv --python "$python" "$work/build" </dev/null >&2
    "$uv" pip install --python "$work/build/bin/python" --require-hashes -r "$src/build-requirements.txt" </dev/null >&2
    "$uv" build --wheel --no-build-isolation --python "$work/build/bin/python" -o "$work/dist" "$src" </dev/null >&2
    wheel=$(ls "$work/dist"/klepa_engine-*.whl)
    "$uv" pip install --python "$venv/bin/python" --no-deps --reinstall "$wheel" </dev/null >&2
}

terminal() { # the terminal's own device (/dev/ttys003): on macOS the questions' event loop reads /dev/tty as ended
    local name
    name=$(ps -o tty= -p $$ 2>/dev/null | tr -d ' ') || return 1
    case "$name" in "" | "?" | "??") return 1 ;; esac
    (: <"/dev/$name") 2>/dev/null || return 1
    echo "/dev/$name"
}

run_setup() { # python instance: the questions need a terminal; under `curl | bash` that is the terminal's device
    local python=$1 instance=$2 device
    if [ -t 0 ]; then
        "$python" -m klepa_core setup --instance "$instance"
    elif device=$(terminal); then
        "$python" -m klepa_core setup --instance "$instance" <"$device"
    else
        say "Klepa is installed. Its questions need a terminal: run"
        say "  $(quote "$(programs_home)/$instance/klepa") setup --instance $instance"
    fi
}

prepare() { # source root: uv, the release and a venv for this version, in a folder removed when the run ends
    local source=$1 root=$2
    WORK=$(mktemp -d)
    # shellcheck disable=SC2064  # the folder is known now
    trap "rm -rf '$WORK'" EXIT
    export UV_CACHE_DIR="$WORK/cache" UV_NO_CONFIG=1
    get_uv "$WORK"
    get_source "$source" "$WORK"
    VENV="$root/venv-$KLEPA_VERSION"
    make_venv "$UV" "$root" "$SRC" "$WORK" "$VENV"
    write_command "$root"
}

main() {
    local instance=family source="" root="" build=0 have python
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
        --root) # with --build-venv: the program folder, for an install without a name
            [ $# -ge 2 ] || die "--root needs a folder"
            root=$2
            shift 2
            ;;
        --build-venv) # for Core's upgrade: only this version's venv (and the command), nothing else
            build=1
            shift
            ;;
        -h | --help)
            say "usage: install.sh [--instance NAME] [--source FILE]  (Klepa $KLEPA_VERSION)"
            say "  --instance NAME   this Klepa's name (default: family)"
            say "  --source FILE     a release tarball downloaded by hand"
            say "An installed Klepa of an older version is upgraded."
            return 0
            ;;
        *) die "unknown option: $1" ;;
        esac
    done
    check_mac
    if [ "$build" = 1 ]; then
        [ -n "$root" ] || root="$(programs_home)/$instance"
        prepare "$source" "$root"
        case "$root/" in "$(programs_home)/"*) write_dispatcher quiet ;; esac # nobody reads what it says here
        echo "$VENV/bin/python"
        return
    fi
    [ -z "$root" ] || die "--root goes with --build-venv only"
    valid_instance "$instance" || die "'$instance' cannot name a Klepa: a lowercase letter, then up to 15 lowercase \
letters, digits or '-' (not $RESERVED)"
    root="$(programs_home)/$instance"
    if installed "$instance"; then # never reinstalled under a running Core: setup goes on, or the upgrade
        have=$(installed_version "$instance")
        python=$(core_python "$instance")
        [ -n "$have" ] || [ -x "$root/klepa" ] || write_command "$root" # the hint below names it
        [ -n "$have" ] || die "a Klepa named '$instance' is installed, but this script cannot tell its version; \
choose another name with --instance, or see $(quote "$root/klepa") service status"
        if older "$have" "$KLEPA_VERSION"; then
            hold_upgrades "$python" "$instance"
            have=$(installed_version "$instance") # another upgrade may have ended just before
            python=$(core_python "$instance")
        fi
        if [ "$have" = "$KLEPA_VERSION" ]; then
            exec 9>&-
            write_command "$root"
            write_dispatcher
            run_setup "$python" "$instance"
            return
        fi
        older "$have" "$KLEPA_VERSION" || die "the Klepa named '$instance' is newer ($have) than this installer \
($KLEPA_VERSION)"
        say "Upgrading the Klepa named '$instance' from $have to $KLEPA_VERSION"
        prepare "$source" "$root"
        write_dispatcher
        exec 9>&- # the upgrade takes the lock itself; a run that gets in between finds a whole venv
        "$VENV/bin/python" -m klepa_core upgrade --instance "$instance" --to "$KLEPA_VERSION" --venv "$VENV" \
            </dev/null
        return
    fi
    prepare "$source" "$root"
    write_dispatcher
    run_setup "$VENV/bin/python" "$instance"
}

[ -n "${KLEPA_INSTALL_LIB:-}" ] || main "$@"
