#!/usr/bin/env bash
# ==============================================================================
# MusicVault v3.0.1 — Automated Dependency & Installation Script (no acoustic dependencies)
# Supports: Debian/Ubuntu (including Termux PRoot) and Native Termux on Android
# Preserves existing config/DB/locks and never edits owner data.
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ ! -f "$SCRIPT_DIR/setup.py" ]; then
    echo "[✗] Error: setup.py not found in $SCRIPT_DIR. Run install.sh from a MusicVault repository checkout." >&2
    exit 1
fi

EXPECTED_VERSION="$(sed -n 's/^[[:space:]]*version="\([0-9][0-9.]*\)".*/\1/p' "$SCRIPT_DIR/setup.py" | head -n 1)"
if [ -z "$EXPECTED_VERSION" ]; then
    echo "[✗] Error: could not determine package version from setup.py." >&2
    exit 1
fi

OS_RELEASE_FILE="${MUSICVAULT_OS_RELEASE:-/etc/os-release}"
EFFECTIVE_UID="${MUSICVAULT_EFFECTIVE_UID:-$(id -u)}"
DRY_RUN_INSTALL="${MUSICVAULT_INSTALL_DRY_RUN:-0}"
DETECT_ONLY=0
SYSTEM_EDITABLE="${MUSICVAULT_SYSTEM_EDITABLE:-0}"
SKIP_OS_DEPS=0
WITH_LOCAL_APP=0
PYTHON_BIN="${MUSICVAULT_PYTHON_BIN:-python3}"

for arg in "$@"; do
    case "$arg" in
        --detect-only)
            DETECT_ONLY=1
            ;;
        --dry-run)
            DRY_RUN_INSTALL=1
            ;;
        --system-editable|--debian-system)
            SYSTEM_EDITABLE=1
            ;;
        --venv)
            SYSTEM_EDITABLE=0
            ;;
        --skip-os-deps)
            SKIP_OS_DEPS=1
            ;;
        --with-local-app)
            WITH_LOCAL_APP=1
            ;;
        --help|-h)
            cat <<EOF
Usage: ./install.sh [OPTIONS]

Options:
  --venv              Install into isolated .venv (default; uses system-site-packages on Debian/Ubuntu)
  --system-editable   Use Debian apt-backed editable install (explicit; never modifies system Python by default)
  --with-local-app    Also install optional Local app dependencies (fastapi, uvicorn, httpx, python-multipart)
  --skip-os-deps      Skip the OS package-manager step (for pre-provisioned/offline environments)
  --detect-only       Print detected environment/package manager and exit
  --dry-run           Print planned commands and checks without modifying system packages or files
  -h, --help          Show this help message

Mandatory package dependencies are declared in setup.py install_requires and verified with
import checks plus 'pip check'. FastAPI/uvicorn are optional extras ([local-app]); missing
optional dependencies are reported clearly and only fail when --with-local-app is selected.
Existing V3 config, operational DB, manual locks and backups are never overwritten.
EOF
            exit 0
            ;;
        *)
            echo "[✗] Unknown option: $arg (use --help)" >&2
            exit 2
            ;;
    esac
done

DISTRO_ID=""
DISTRO_LIKE=""
DISTRO_PRETTY=""
if [ -f "$OS_RELEASE_FILE" ]; then
    while IFS='=' read -r k v; do
        k="${k// /}"
        v="${v%\"}"
        v="${v#\"}"
        v="${v%\'}"
        v="${v#\'}"
        case "$k" in
            ID) DISTRO_ID="${v,,}" ;;
            ID_LIKE) DISTRO_LIKE="${v,,}" ;;
            PRETTY_NAME) DISTRO_PRETTY="$v" ;;
        esac
    done < "$OS_RELEASE_FILE"
fi

IS_DEBIAN_FAMILY=0
if [[ "$DISTRO_ID" == "debian" || "$DISTRO_ID" == "ubuntu" || "$DISTRO_LIKE" == *"debian"* || "$DISTRO_LIKE" == *"ubuntu"* ]]; then
    IS_DEBIAN_FAMILY=1
fi

HAS_APT=0
command -v apt-get >/dev/null 2>&1 && HAS_APT=1
HAS_PKG=0
command -v pkg >/dev/null 2>&1 && HAS_PKG=1

SELECTED_ENV=""
PKG_MGR=""

if [ "$IS_DEBIAN_FAMILY" -eq 1 ]; then
    if [ "$HAS_APT" -eq 1 ]; then
        SELECTED_ENV="debian_apt"
        PKG_MGR="apt-get"
    else
        echo "[✗] Detected Debian/Ubuntu ($DISTRO_PRETTY) via $OS_RELEASE_FILE, but apt-get is unavailable." >&2
        exit 1
    fi
elif [ -n "$DISTRO_ID" ] && [ "$DISTRO_ID" != "android" ] && [ "$DISTRO_ID" != "termux" ]; then
    if [ "$HAS_APT" -eq 1 ]; then
        SELECTED_ENV="linux_apt"
        PKG_MGR="apt-get"
    else
        SELECTED_ENV="generic_linux"
        PKG_MGR="none"
    fi
else
    if [ "$HAS_PKG" -eq 1 ]; then
        if [ "$EFFECTIVE_UID" = "0" ]; then
            echo "[✗] Refusing to run Termux 'pkg' as root (UID 0)." >&2
            echo "    If you are inside a PRoot distro, ensure /etc/os-release and apt-get are present." >&2
            echo "    If you are in native Termux, exit root/su before running ./install.sh." >&2
            exit 1
        fi
        SELECTED_ENV="native_termux"
        PKG_MGR="pkg"
    elif [ "$HAS_APT" -eq 1 ]; then
        SELECTED_ENV="linux_apt"
        PKG_MGR="apt-get"
    else
        SELECTED_ENV="generic_linux"
        PKG_MGR="none"
    fi
fi

if [ "$DETECT_ONLY" -eq 1 ]; then
    echo "SELECTED_ENV=$SELECTED_ENV"
    echo "PKG_MGR=$PKG_MGR"
    echo "DISTRO_ID=${DISTRO_ID:-none}"
    echo "EFFECTIVE_UID=$EFFECTIVE_UID"
    echo "CHECKOUT_DIR=$SCRIPT_DIR"
    echo "EXPECTED_VERSION=$EXPECTED_VERSION"
    exit 0
fi

run_cmd() {
    if [ "$DRY_RUN_INSTALL" -eq 1 ]; then
        echo "[DRY-RUN] $*"
    else
        "$@"
    fi
}

echo "=========================================================="
echo "   Music Vault Manager v$EXPECTED_VERSION — Environment Installer   "
echo "=========================================================="
echo "  Environment: $SELECTED_ENV (${DISTRO_PRETTY:-Termux/POSIX})"
echo "  Package mgr: $PKG_MGR"
echo "  Checkout:    $SCRIPT_DIR (stable editable source)"
echo "  Install mode: $([ "$SYSTEM_EDITABLE" -eq 1 ] && echo 'explicit system editable' || echo 'isolated .venv')"
echo "  Local app optional extra: $([ "$WITH_LOCAL_APP" -eq 1 ] && echo 'requested' || echo 'not requested (mandatory CLI core only)')"

# 1. OS / Distribution Dependencies
if [ "$SKIP_OS_DEPS" -eq 1 ]; then
    echo "[!] Skipping OS package-manager step (--skip-os-deps)."
elif [[ "$SELECTED_ENV" == "debian_apt" || "$SELECTED_ENV" == "linux_apt" ]]; then
    APT_PREFIX=()
    if [ "$EFFECTIVE_UID" != "0" ]; then
        if command -v sudo >/dev/null 2>&1; then
            APT_PREFIX=(sudo)
        else
            echo "[✗] Non-root user without sudo cannot run apt-get." >&2
            exit 1
        fi
    fi
    echo "[+] Installing Debian/Ubuntu packages via apt-get (never using Termux pkg)..."
    run_cmd "${APT_PREFIX[@]}" apt-get update -y
    run_cmd "${APT_PREFIX[@]}" apt-get install -y \
        python3 python3-pip python3-venv python3-setuptools python3-wheel \
        python3-mutagen python3-requests python3-cryptography python3-cffi python3-openpyxl \
        python3-googleapi python3-google-auth python3-google-auth-oauthlib \
        python3-google-auth-httplib2 python3-pytest
elif [ "$SELECTED_ENV" = "native_termux" ]; then
    echo "[+] Installing native Termux packages via pkg..."
    run_cmd pkg update -y
    run_cmd pkg install -y python python-pip python-cryptography python-cffi openpyxl
else
    echo "[!] No managed OS package step for '$SELECTED_ENV'; relying on existing Python 3.11+ environment."
fi

# 2. Install Python Package (real dependency resolution; never --no-deps)
PIP_SPEC="."
if [ "$WITH_LOCAL_APP" -eq 1 ]; then
    PIP_SPEC=".[local-app]"
fi

TARGET_PY="$PYTHON_BIN"
ENTRYPOINT=""
INSTALL_MODE="system"

if [ "$SYSTEM_EDITABLE" -eq 1 ]; then
    echo "[+] Installing editable package into the explicitly selected system environment..."
    run_cmd "$PYTHON_BIN" -m pip install --no-build-isolation --break-system-packages -e "$PIP_SPEC"
    TARGET_PY="$PYTHON_BIN"
    INSTALL_MODE="system"
else
    VENV_DIR="$SCRIPT_DIR/.venv"
    VENV_PY="$VENV_DIR/bin/python"
    echo "[+] Preparing isolated virtual environment at $VENV_DIR (existing packages/config/DB preserved)..."
    if [[ "$SELECTED_ENV" == "debian_apt" || "$SELECTED_ENV" == "linux_apt" ]]; then
        run_cmd "$PYTHON_BIN" -m venv --system-site-packages "$VENV_DIR"
    else
        run_cmd "$PYTHON_BIN" -m venv "$VENV_DIR"
    fi
    if [ "$DRY_RUN_INSTALL" -eq 0 ]; then
        if ! "$VENV_PY" -c "import setuptools, wheel" >/dev/null 2>&1; then
            echo "[+] Installing build helpers (setuptools, wheel) in the isolated venv..."
            "$VENV_PY" -m pip install setuptools wheel
        fi
    else
        echo "[DRY-RUN] verify build helpers exist or run: $VENV_PY -m pip install setuptools wheel"
    fi
    run_cmd "$VENV_PY" -m pip install --no-build-isolation -e "$PIP_SPEC"
    TARGET_PY="$VENV_PY"
    ENTRYPOINT="$VENV_DIR/bin/musicvault"
    INSTALL_MODE="venv"
fi

# 3. Preserve Existing Configuration / Operational Data (never overwrite or create legacy .env)
echo "[+] Checking existing configuration and data locations (read-only preservation)..."
V3_CFG_DIR="${MUSICVAULT_V3_CONFIG_DIR:-$HOME/.config/musicvault-v3}"
LEGACY_CFG_DIR="${MUSICVAULT_CONFIG_DIR:-$HOME/.config/musicvault}"
for label_path in \
    "V3 config:${V3_CFG_DIR}" \
    "legacy config:${LEGACY_CFG_DIR}"; do
    label="${label_path%%:*}"
    path="${label_path#*:}"
    if [ -e "$path" ]; then
        echo "[✓] Preserved existing $label at $path (not modified)"
    else
        echo "[i] No existing $label at $path; installer does not create or overwrite config/secrets"
    fi
done
if [ -n "${MUSICVAULT_V3_DB:-}" ] && [ -e "${MUSICVAULT_V3_DB}" ]; then
    echo "[✓] Preserved existing operational DB at ${MUSICVAULT_V3_DB} (not modified)"
fi
for candidate_db in \
    "$SCRIPT_DIR/.v3-artifacts/v3_candidate/operational/musicvault_v3_operational.db" \
    "$SCRIPT_DIR/.v3-artifacts/v301_repair_20261217/musicvault_v3_operational_pre_v301_backup.sqlite"; do
    if [ -e "$candidate_db" ]; then
        echo "[✓] Found existing DB/backup (left untouched): $candidate_db"
    fi
done

# 4. Runtime / Dependency / Module / Entrypoint Verification
if [ "$DRY_RUN_INSTALL" -eq 1 ]; then
    echo "[DRY-RUN] Skipping live runtime verification; target interpreter: $TARGET_PY"
    "$PYTHON_BIN" -c "
import sys
if sys.version_info < (3, 11):
    sys.stderr.write('[✗] Unsupported Python ' + sys.version.split()[0] + '; Python 3.11+ is required.\n')
    sys.exit(1)
print(f'[DRY-RUN] Python {sys.version.split()[0]} satisfies the 3.11+ requirement')
expected_version = '$EXPECTED_VERSION'
need_local = '$WITH_LOCAL_APP' == '1'
print(f'[DRY-RUN] Would verify mandatory imports, installed musicvault module path/version {expected_version}, console entrypoints, pip check, and optional [local-app] status' + (' (required by --with-local-app)' if need_local else ' (advisory only)'))
"
else
    if [ "$INSTALL_MODE" = "venv" ]; then
        ENTRYPOINT="$SCRIPT_DIR/.venv/bin/musicvault"
    fi
    echo "[+] Verifying Python runtime, mandatory imports, module provenance, version, entrypoints and dependencies..."
    if ! "$TARGET_PY" - "$SCRIPT_DIR" "$EXPECTED_VERSION" "$WITH_LOCAL_APP" <<'PY'
import importlib
import importlib.metadata as md
import pathlib
import sys
import sysconfig

checkout = pathlib.Path(sys.argv[1]).resolve()
expected = sys.argv[2]
need_local = sys.argv[3] == "1"

if sys.version_info < (3, 11):
    sys.stderr.write(f"[✗] Unsupported Python {sys.version.split()[0]}; Python 3.11+ is required.\n")
    sys.exit(1)

required = (
    "mutagen", "requests", "openpyxl", "googleapiclient", "google.auth",
    "google_auth_oauthlib", "google_auth_httplib2", "cryptography", "cffi", "musicvault",
)
missing = []
for mod in required:
    try:
        importlib.import_module(mod)
    except Exception as exc:  # noqa: BLE001
        missing.append(f"{mod} ({type(exc).__name__}: {exc})")
if missing:
    sys.stderr.write("[✗] Missing mandatory runtime imports: " + ", ".join(missing) + "\n")
    sys.stderr.write("    Run ./install.sh (without --no-deps) and check pip check output.\n")
    sys.exit(1)

import musicvault
module_path = pathlib.Path(musicvault.__file__).resolve()
if checkout not in module_path.parents:
    sys.stderr.write(f"[✗] musicvault imported from unexpected path {module_path}; expected checkout {checkout}\n")
    sys.exit(1)
if getattr(musicvault, "__version__", "") != expected:
    sys.stderr.write(f"[✗] musicvault.__version__={musicvault.__version__!r}, expected {expected!r}\n")
    sys.exit(1)
try:
    dist_version = md.version("musicvault")
except Exception as exc:  # noqa: BLE001
    sys.stderr.write(f"[✗] musicvault distribution metadata not found ({exc}); package not installed correctly\n")
    sys.exit(1)
if dist_version != expected:
    sys.stderr.write(f"[✗] installed distribution version {dist_version!r}, expected {expected!r}\n")
    sys.exit(1)

try:
    eps = md.entry_points(group="console_scripts")
except TypeError:
    eps = md.entry_points().get("console_scripts", [])
by_name = {ep.name: ep for ep in eps}
for ep_name in ("musicvault", "musicvault-local"):
    ep = by_name.get(ep_name)
    if ep is None:
        sys.stderr.write(f"[✗] Missing console entrypoint metadata: {ep_name}\n")
        sys.exit(1)
    try:
        loaded = ep.load()
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[✗] Entrypoint {ep_name} failed to load: {type(exc).__name__}: {exc}\n")
        sys.exit(1)
    if not callable(loaded):
        sys.stderr.write(f"[✗] Entrypoint {ep_name} is not callable\n")
        sys.exit(1)

optional = ("fastapi", "uvicorn", "httpx", "multipart")
optional_missing = []
for mod in optional:
    try:
        importlib.import_module(mod)
    except Exception:
        optional_missing.append(mod)
if need_local and optional_missing:
    sys.stderr.write("[✗] --with-local-app requested but optional imports are missing: " + ", ".join(optional_missing) + "\n")
    sys.stderr.write("    Install with: python -m pip install 'musicvault[local-app]'\n")
    sys.exit(1)

scripts_dir = pathlib.Path(sysconfig.get_path("scripts"))
print(f"[✓] Python {sys.version.split()[0]} runtime imports satisfied")
print(f"[✓] musicvault {dist_version} module: {module_path}")
print(f"[✓] console entrypoints present: musicvault, musicvault-local (scripts: {scripts_dir})")
print(f"[i] optional [local-app] imports: {'INSTALLED' if not optional_missing else 'MISSING: ' + ', '.join(optional_missing)}")
PY
    then
        echo "[✗] Installation check failed: runtime/module/entrypoint verification did not pass." >&2
        exit 1
    fi

    echo "[+] Running pip dependency consistency check (pip check)..."
    if ! "$TARGET_PY" -m pip check; then
        echo "[✗] Installation check failed: pip check reported unresolved/missing dependencies." >&2
        exit 1
    fi

    echo "[+] Verifying actual CLI entrypoint and version output..."
    if [ "$INSTALL_MODE" = "venv" ]; then
        if [ ! -x "$SCRIPT_DIR/.venv/bin/musicvault" ]; then
            echo "[✗] Expected console entrypoint not found: $SCRIPT_DIR/.venv/bin/musicvault" >&2
            exit 1
        fi
        ENTRY_OUT="$("$SCRIPT_DIR/.venv/bin/musicvault" --version)"
    else
        SCRIPTS_DIR="$("$TARGET_PY" -c 'import sysconfig; print(sysconfig.get_path("scripts"))')"
        if [ -x "$SCRIPTS_DIR/musicvault" ]; then
            ENTRY_OUT="$("$SCRIPTS_DIR/musicvault" --version)"
        else
            ENTRY_OUT="$("$TARGET_PY" -m musicvault --version)"
            echo "[!] Console script was not found under $SCRIPTS_DIR; module entrypoint works. Add $SCRIPTS_DIR to PATH."
        fi
    fi
    if [ "$ENTRY_OUT" != "musicvault $EXPECTED_VERSION" ]; then
        echo "[✗] Entrypoint version mismatch: expected 'musicvault $EXPECTED_VERSION', got '$ENTRY_OUT'" >&2
        exit 1
    fi
    echo "[✓] Entrypoint output: $ENTRY_OUT"
fi

echo "=========================================================="
echo " [✓] Music Vault Manager v$EXPECTED_VERSION setup verified!"
if [ "$SYSTEM_EDITABLE" -eq 1 ]; then
    echo "     Run status check:   musicvault v3 status"
    echo "     Launch menu:        musicvault v3 menu"
else
    echo "     Run status check:   .venv/bin/musicvault v3 status"
    echo "     Launch menu:        .venv/bin/musicvault v3 menu"
fi
echo "     Keep checkout stable: $SCRIPT_DIR (editable install points here)"
echo "     Existing config, operational DB, locks and backups were not modified."
echo "=========================================================="
