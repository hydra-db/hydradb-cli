#!/usr/bin/env bash
# Install HydraDB CLI from GitHub Releases.
# Usage:
#   curl -fsSL https://cli.hydradb.com/install | bash
#
# Optional (the variable must be set for bash, not for curl):
#   curl -fsSL ... | HYDRADB_CLI_VERSION=0.2.0 bash   # install one version
#   curl -fsSL ... | HYDRADB_CLI_FORCE=1 bash         # reinstall the same version
#
# The wheel is downloaded from the GitHub release; its runtime dependencies
# (typer, httpx, rich, hydradb-sdk) still resolve from PyPI as usual.
#
# Install methods, in this order:
#   1. pipx, when pipx is on PATH.
#   2. A private virtual environment in ~/.local/share/hydradb-cli/venv, with
#      a symlink in ~/.local/bin. This works on Debian and Ubuntu, where
#      `pip install --user` is refused (PEP 668), and it does not need the
#      python3-venv package if pip is installed.
#   3. pip install --user, only when Python allows it (no PEP 668 marker).
# A re-run keeps the method that the existing install used.

# Everything runs from main, called on the last line, so a partial download
# through `curl | bash` cannot run a partial script.

set -euo pipefail

REPO="${HYDRADB_CLI_REPO:-hydra-db/hydradb-cli}"
PACKAGE_NAME="${HYDRADB_CLI_PACKAGE:-hydradb-cli}"
COMMAND_NAME="${HYDRADB_CLI_COMMAND:-hydradb}"
VERSION="${HYDRADB_CLI_VERSION:-}"
FORCE="${HYDRADB_CLI_FORCE:-0}"
INSTALL_HOME="${HYDRADB_CLI_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/hydradb-cli}"
BIN_DIR="${HYDRADB_CLI_BIN_DIR:-$HOME/.local/bin}"
VENV_DIR="${INSTALL_HOME}/venv"

PIP_FLAGS=(--disable-pip-version-check --no-input)

info() {
  printf '\033[1;34m[hydradb]\033[0m %s\n' "$1"
}

warn() {
  printf '\033[1;33m[hydradb]\033[0m %s\n' "$1" >&2
}

fail() {
  printf '\033[1;31m[hydradb]\033[0m %s\n' "$1" >&2
  exit 1
}

find_python() {
  for candidate in python3.13 python3.12 python3.11 python3.10 python3 python; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if "$candidate" - <<'PY' >/dev/null 2>&1
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY
      then
        printf '%s' "$candidate"
        return 0
      fi
    fi
  done

  return 1
}

# Resolve the newest published release by following the /releases/latest
# redirect, which lands on /releases/tag/<tag>. This uses no API quota. The tag
# is returned verbatim: releases are conventionally tagged `vX.Y.Z`, but an
# unprefixed tag is a valid release too.
resolve_latest_tag() {
  "$PYTHON" - "$REPO" <<'PY'
import sys
import urllib.request

repo = sys.argv[1]
url = f"https://github.com/{repo}/releases/latest"
try:
    with urllib.request.urlopen(url, timeout=30) as response:
        final = response.url
except Exception as exc:  # noqa: BLE001 - any failure means "could not resolve"
    print(f"  reason: {exc}", file=sys.stderr)
    raise SystemExit(1) from None

tag = final.rstrip("/").rsplit("/", 1)[-1]
if not tag or tag == "latest":
    print(f"  reason: no published release found at {url}", file=sys.stderr)
    raise SystemExit(1)

print(tag)
PY
}

# Quiet: a miss on the first candidate is expected, so the diagnostic is the
# list of URLs tried, reported once by the caller.
asset_exists() {
  "$PYTHON" - "$1" <<'PY' >/dev/null 2>&1
import sys
import urllib.request

request = urllib.request.Request(sys.argv[1], method="HEAD")
with urllib.request.urlopen(request, timeout=30):
    pass
PY
}

resolve_wheel_url() {
  local candidate_tags tag candidate tried=""

  if [ -n "$VERSION" ]; then
    # A pinned version is not a tag, so both spellings have to be tried.
    candidate_tags="v${VERSION} ${VERSION}"
  else
    info "Resolving latest release of ${REPO}"
    tag="$(resolve_latest_tag || true)"
    if [ -z "$tag" ]; then
      fail "Could not resolve the latest release. Pin one with HYDRADB_CLI_VERSION=<x.y.z> and try again."
    fi
    VERSION="${tag#v}"
    candidate_tags="$tag"
  fi

  # setuptools normalises the distribution name in artifact filenames.
  local dist_name wheel_name
  dist_name="$(printf '%s' "$PACKAGE_NAME" | tr '-' '_')"
  wheel_name="${dist_name}-${VERSION}-py3-none-any.whl"

  WHEEL_URL=""
  for tag in $candidate_tags; do
    candidate="https://github.com/${REPO}/releases/download/${tag}/${wheel_name}"
    tried="${tried}
  ${candidate}"
    if asset_exists "$candidate"; then
      WHEEL_URL="$candidate"
      return 0
    fi
  done

  fail "No wheel found for version ${VERSION}. Tried:${tried}

  Check https://github.com/${REPO}/releases for available versions."
}

has_pipx() {
  command -v pipx >/dev/null 2>&1
}

# These read the whole listing before grep runs. With pipefail, `cmd | grep -q`
# can fail when grep exits early and cmd gets SIGPIPE.
pipx_has_package() {
  local listing
  has_pipx || return 1
  listing="$(pipx list 2>/dev/null || true)"
  printf '%s\n' "$listing" | grep -q "package ${PACKAGE_NAME} "
}

pip_user_has_package() {
  local listing
  listing="$("$PYTHON" -m pip list --user --format=freeze --disable-pip-version-check 2>/dev/null || true)"
  printf '%s\n' "$listing" | grep -qi "^${PACKAGE_NAME}=="
}

# PEP 668: a distribution marks its Python as externally managed, and pip then
# refuses `pip install --user`.
externally_managed() {
  "$PYTHON" - <<'PY'
import os
import sys
import sysconfig

marker = os.path.join(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED")
raise SystemExit(0 if sys.prefix == sys.base_prefix and os.path.isfile(marker) else 1)
PY
}

has_ensurepip() {
  "$PYTHON" -c 'import ensurepip, venv' >/dev/null 2>&1
}

# Debian and Ubuntu ship ensurepip only in python3-venv. Without it, a venv can
# still be made with --without-pip and filled by the system pip through its
# --python option, which needs pip 22.3 or later.
system_pip_can_target() {
  "$PYTHON" -c 'import venv' >/dev/null 2>&1 || return 1
  "$PYTHON" - <<'PY' >/dev/null 2>&1
import pip

major, minor = (int(part) for part in pip.__version__.split(".")[:2])
raise SystemExit(0 if (major, minor) >= (22, 3) else 1)
PY
}

can_make_venv() {
  [ -x "${VENV_DIR}/bin/python" ] || has_ensurepip || system_pip_can_target
}

install_with_pipx() {
  info "Installing with pipx"

  # The spec is a URL, so pipx cannot resolve an upgrade from it; a forced
  # install is the only path that reliably replaces an existing version.
  if [ "$FORCE" = "1" ] || pipx_has_package; then
    pipx install --force "$WHEEL_URL"
  else
    pipx install "$WHEEL_URL"
  fi
}

link_command() {
  local target="${VENV_DIR}/bin/${COMMAND_NAME}"
  local link="${BIN_DIR}/${COMMAND_NAME}"

  mkdir -p "$BIN_DIR"

  if [ -e "$link" ] || [ -L "$link" ]; then
    if [ "$(readlink "$link" 2>/dev/null || true)" != "$target" ] && [ "$FORCE" != "1" ]; then
      warn "${link} already exists and was not made by this installer. It was not changed."
      warn "Run ${target} directly, remove ${link}, or run again with HYDRADB_CLI_FORCE=1 to replace it."
      LINK_SKIPPED=1
      return 0
    fi
  fi

  ln -sfn "$target" "$link"
}

install_with_venv() {
  local created=0
  local -a pip_cmd venv_args

  info "Installing into ${VENV_DIR}"

  if [ ! -x "${VENV_DIR}/bin/python" ]; then
    mkdir -p "$INSTALL_HOME"
    # --clear replaces a venv that broke, for example after the system
    # Python was upgraded and bin/python points to nothing.
    venv_args=(--clear)
    if ! has_ensurepip; then
      venv_args+=(--without-pip)
    fi
    if ! "$PYTHON" -m venv "${venv_args[@]}" "$VENV_DIR"; then
      rm -rf "$VENV_DIR"
      no_method_help
    fi
    created=1
  fi

  if "${VENV_DIR}/bin/python" -m pip --version >/dev/null 2>&1; then
    pip_cmd=("${VENV_DIR}/bin/python" -m pip)
  else
    pip_cmd=("$PYTHON" -m pip --python "${VENV_DIR}/bin/python")
  fi

  local -a mode=(--upgrade)
  if [ "$FORCE" = "1" ]; then
    mode=(--force-reinstall)
  fi

  if ! "${pip_cmd[@]}" install "${PIP_FLAGS[@]}" "${mode[@]}" "$WHEEL_URL"; then
    # Remove only a venv made by this run. A failed upgrade leaves the old
    # install in place, because pip resolves everything before it uninstalls.
    if [ "$created" = "1" ]; then
      rm -rf "$VENV_DIR"
    fi
    fail "pip could not install ${PACKAGE_NAME} ${VERSION}. See the pip output above."
  fi

  link_command
}

install_with_pip_user() {
  info "Installing with pip install --user"

  if [ "$FORCE" = "1" ]; then
    "$PYTHON" -m pip install "${PIP_FLAGS[@]}" --user --force-reinstall "$WHEEL_URL"
  else
    "$PYTHON" -m pip install "${PIP_FLAGS[@]}" --user --upgrade "$WHEEL_URL"
  fi
}

no_method_help() {
  fail "Cannot install: pipx is not installed, and this Python cannot make a virtual environment or install with pip --user.
  Do one of these, then run the installer again:
    Debian or Ubuntu:  sudo apt install pipx
    Fedora:            sudo dnf install pipx
    macOS (Homebrew):  brew install pipx
    Other systems:     see https://pipx.pypa.io/stable/installation/"
}

python_user_bin() {
  "$PYTHON" - <<'PY'
import os
import site

if os.name == "nt":
    print(os.path.join(site.USER_BASE, "Scripts"))
else:
    print(os.path.join(site.USER_BASE, "bin"))
PY
}

path_has() {
  case ":${PATH}:" in
    *":$1:"*) return 0 ;;
    *) return 1 ;;
  esac
}

report() {
  local bin_dir="$1"
  local exe="${bin_dir}/${COMMAND_NAME}"

  if [ "${METHOD}" = "venv" ] && [ "${LINK_SKIPPED:-0}" = "1" ]; then
    exe="${VENV_DIR}/bin/${COMMAND_NAME}"
    bin_dir="${VENV_DIR}/bin"
  fi

  if [ ! -x "$exe" ] && command -v "$COMMAND_NAME" >/dev/null 2>&1; then
    exe="$(command -v "$COMMAND_NAME")"
    bin_dir="$(dirname "$exe")"
  fi

  if [ ! -x "$exe" ]; then
    fail "Installation finished, but '${COMMAND_NAME}' was not found in ${bin_dir}."
  fi

  if ! "$exe" --version; then
    fail "Installation finished, but '${exe} --version' failed."
  fi
  info "Installed successfully with ${METHOD}"

  if ! path_has "$bin_dir"; then
    warn "${bin_dir} is not on your PATH. Add this line to your shell profile:"
    # shellcheck disable=SC2016 # $PATH is meant for the user's profile, not expanded here.
    printf '\n  export PATH="%s:$PATH"\n\n' "$bin_dir" >&2
  fi
}

main() {
  PYTHON="$(find_python || true)"
  if [ -z "$PYTHON" ]; then
    fail "Python 3.10 or higher is required. Install Python 3.10+ and run this again."
  fi

  local python_version
  python_version="$("$PYTHON" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')"
  info "Using Python ${python_version}"

  resolve_wheel_url
  info "Installing ${PACKAGE_NAME} ${VERSION}"

  # Keep the method of an existing install, so a re-run upgrades it in place
  # instead of making a second copy.
  if pipx_has_package; then
    METHOD=pipx
  elif [ -x "${VENV_DIR}/bin/python" ]; then
    METHOD=venv
  elif pip_user_has_package && ! externally_managed; then
    METHOD=pip-user
  elif has_pipx; then
    METHOD=pipx
  elif can_make_venv; then
    METHOD=venv
  elif "$PYTHON" -m pip --version >/dev/null 2>&1 && ! externally_managed; then
    METHOD=pip-user
  else
    no_method_help
  fi

  case "$METHOD" in
    pipx)
      install_with_pipx
      report "$(pipx environment --value PIPX_BIN_DIR 2>/dev/null || printf '%s' "$BIN_DIR")"
      ;;
    venv)
      install_with_venv
      report "$BIN_DIR"
      ;;
    pip-user)
      install_with_pip_user
      report "$(python_user_bin)"
      ;;
  esac
}

main "$@"
