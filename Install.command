#!/bin/zsh
set -euo pipefail
umask 077

project_url='https://github.com/chuxuanfu/uscis-tracker.git'
project_dir="$HOME/uscis-tracker"
source_dir="${0:A:h}"
skip_model=0
build_only=0
build_destination=""

usage() {
    cat <<'HELP'
Double-click Install.command in Finder, or run:
  /bin/zsh Install.command
  /bin/zsh Install.command --skip-model
  /bin/zsh Install.command --build-only /path/to/output

macOS 15 or later. Apple Silicon and Intel are supported for the tracker.
Local Qwen requires Apple Silicon with at least 48 GiB RAM and about 45 GiB free disk.
Automatic polling requires an approved USCIS production Case Status API.
Internal myUSCIS JSON is available through manual import.
HELP
}

while (( $# )); do
    case "$1" in
        --skip-model) skip_model=1; shift ;;
        --build-only)
            (( $# >= 2 )) || { usage; exit 2; }
            build_only=1; build_destination="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage; exit 2 ;;
    esac
done

if [[ "$(/usr/bin/uname -s)" != Darwin ]]; then
    print -u2 "USCIS Tracker needs macOS."
    exit 1
fi
mac_version="$(/usr/bin/sw_vers -productVersion)"
if (( ${mac_version%%.*} < 15 )); then
    print -u2 "USCIS Tracker needs macOS 15 or later."
    exit 1
fi

ensure_toolchain() {
    if /usr/bin/xcode-select -p >/dev/null 2>&1 && /usr/bin/xcrun --find swiftc >/dev/null 2>&1; then
        return
    fi
    print "Approve Apple's Command Line Tools installer when it opens. This window will wait."
    /usr/bin/xcode-select --install || true
    for attempt in {1..360}; do
        if /usr/bin/xcode-select -p >/dev/null 2>&1 && /usr/bin/xcrun --find swiftc >/dev/null 2>&1; then
            return
        fi
        sleep 5
    done
    print -u2 "Apple Command Line Tools did not finish. Complete the Apple installer, then double-click this file again."
    return 1
}

if (( ! build_only )); then
    print "Automatic case status polling requires an approved USCIS production Case Status API."
    print "Internal myUSCIS JSON is available through manual import."
fi

ensure_toolchain
python=/usr/bin/python3
"$python" -c 'import ssl, sqlite3, zoneinfo; assert __import__("sys").version_info >= (3, 9)'
scratch="$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/uscis-tracker-install.XXXXXXXX")"
clone_stage=""
app_stage=""
cleanup() {
    /bin/rm -rf -- "$scratch"
    [[ -z "$clone_stage" ]] || /bin/rm -rf -- "$clone_stage"
    [[ -z "$app_stage" ]] || /bin/rm -rf -- "$app_stage"
}
trap cleanup EXIT

if (( ! build_only )) && [[ ! -e "$project_dir" ]]; then
    print "Saving the repository to ~/uscis-tracker…"
    clone_stage="$(/usr/bin/mktemp -d "$HOME/.uscis-tracker-source.XXXXXXXX")"
    /usr/bin/git clone --depth 1 "$project_url" "$clone_stage/checkout"
    if [[ -e "$project_dir" || -L "$project_dir" ]]; then
        print -u2 "The project folder appeared during cloning. Its contents were left intact."
    else
        /bin/mv "$clone_stage/checkout" "$project_dir"
    fi
fi
if [[ ! -f "$source_dir/build.sh" ]]; then
    if [[ ! -f "$project_dir/build.sh" ]]; then
        print -u2 "No project source was found. Download the project or move the existing ~/uscis-tracker aside."
        exit 1
    fi
    source_dir="$project_dir"
fi

if (( build_only )); then
    /bin/mkdir -p "$build_destination"
    /bin/zsh "$source_dir/build.sh" "${build_destination:A}"
    exit 0
fi

print "Building the native macOS app…"
/bin/zsh "$source_dir/build.sh" "$scratch/build"
built="$scratch/build/USCIS Tracker.app"
applications=/Applications
if [[ ! -w "$applications" ]]; then
    applications="$HOME/Applications"
    /bin/mkdir -p "$applications"
fi
target="$applications/USCIS Tracker.app"
app_stage="$(/usr/bin/mktemp -d "$applications/.uscis-tracker-install.XXXXXXXX")"
staged="$app_stage/USCIS Tracker.app"
backup="$app_stage/previous.app"
/usr/bin/ditto "$built" "$staged"
if [[ -e "$target" || -L "$target" ]]; then
    identifier="$(/usr/bin/plutil -extract CFBundleIdentifier raw "$target/Contents/Info.plist" 2>/dev/null || true)"
    if [[ "$identifier" != com.chuxuanfu.uscis-tracker || -L "$target" ]]; then
        print -u2 "An unrelated item named USCIS Tracker.app already exists in $applications."
        exit 1
    fi
    /bin/mv "$target" "$backup"
fi
if ! /bin/mv "$staged" "$target"; then
    [[ ! -e "$backup" ]] || /bin/mv "$backup" "$target"
    exit 1
fi
resources="$target/Contents/Resources"
"$python" "$resources/setup_tracker.py" prepare
launch_status=0
"$python" "$resources/setup_tracker.py" install --app "$target" || launch_status=$?
/usr/bin/open "$target" || print -u2 "Open $target in Finder."

model_status=0
if (( ! skip_model )); then
    "$python" "$resources/provision_model.py" || model_status=$?
fi
print "USCIS Tracker.app installed at: $target"
if (( launch_status )); then
    print -u2 "The app is available. Background registration did not finish. Retry it in Settings from your macOS login session."
fi
if (( model_status )); then
    print -u2 "The app is available with Python rules. Rerun this installer to finish the local model download."
fi
if (( launch_status || model_status )); then
    exit 1
fi
