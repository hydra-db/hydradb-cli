#!/usr/bin/env bash
# Run install.sh in clean containers and check that `hydradb --version` works.
#
# Usage:
#   tests/install/run.sh                 # every scenario
#   tests/install/run.sh u24-pip d12-pip # some scenarios
#   INSTALLER=/path/to/install.sh tests/install/run.sh u24-pip
#
# Needs Docker and network access (GitHub releases and PyPI). Each scenario
# builds a small image once (Docker caches it), then runs the installer as a
# normal user (as root for slim-root*). Scenario names: <distro>-<what is
# installed or what is in the way>.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
INSTALLER="${INSTALLER:-${HERE}/../../install.sh}"
INSTALLER="$(cd "$(dirname "$INSTALLER")" && pwd)/$(basename "$INSTALLER")"
# An older release that has a wheel, used to check pinning and upgrades.
OLD_VERSION="${OLD_VERSION:-0.1.1}"

ALL_SCENARIOS=(
  u24-pip u24-pip-venv u24-pipx u24-pyonly
  u24-venv-pipx u24-venv-other u24-pipx-other
  u22-pip u22-pipx u22-pip-other
  d12-pip d12-pipx
  fedora-pip fedora-pipx
  slim slim-upgrade slim-root slim-root-refuse
  bash32
)

scenario_image() {
  case "$1" in
    u24-*) echo "ubuntu:24.04" ;;
    u22-*) echo "ubuntu:22.04" ;;
    d12-*) echo "debian:12" ;;
    fedora-*) echo "fedora:latest" ;;
    slim | slim-*) echo "python:3.12-slim" ;;
    # GNU bash 3.2, the same major version as /bin/bash on macOS.
    bash32) echo "bash:3.2" ;;
    *) return 1 ;;
  esac
}

scenario_packages() {
  case "$1" in
    u24-venv-pipx) echo "python3 python3-venv pipx" ;;
    u24-venv-other) echo "python3 python3-venv" ;;
    u22-pip-other) echo "python3 python3-pip" ;;
    *-pip) echo "python3 python3-pip" ;;
    *-pip-venv) echo "python3 python3-pip python3-venv" ;;
    *-pipx | *-pipx-other) echo "python3 pipx" ;;
    *-pyonly) echo "python3" ;;
    slim | slim-*) echo "" ;;
    bash32) echo "python3 curl" ;;
    *) return 1 ;;
  esac
}

# Scenarios that run as root, as in a container or CI job.
scenario_user() {
  case "$1" in
    slim-root | slim-root-refuse) echo root ;;
    *) echo u ;;
  esac
}

build_image() {
  local name="$1" base packages install extra="" user
  base="$(scenario_image "$name")"
  packages="$(scenario_packages "$name")"
  user="$(scenario_user "$name")"
  case "$base" in
    fedora:*) install="dnf install -y -q ${packages} shadow-utils && dnf clean all && useradd -m u" ;;
    bash:*) install="apk add --no-cache ${packages} >/dev/null && adduser -D u" ;;
    *) install="apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ca-certificates curl ${packages} >/dev/null && rm -rf /var/lib/apt/lists/* && useradd -m u" ;;
  esac
  case "$name" in
    # pipx is hidden until the test adds /opt/pipx to PATH, so the first
    # install uses a venv and pipx shows up later.
    u24-venv-pipx) extra="RUN mkdir /opt/pipx && mv /usr/bin/pipx /opt/pipx/pipx\n" ;;
  esac
  printf "FROM %s\nRUN %s\n${extra}USER %s\nWORKDIR %s\n" "$base" "$install" "$user" "$([ "$user" = root ] && echo /root || echo /home/u)" |
    docker build -q -t "hydradb-cli-install-test:${name}" - >/dev/null
}

# The steps run inside the container as user `u` (or root). PATH includes
# ~/.local/bin, as it would for a user who followed the installer's PATH hint.
read -r -d '' STEPS <<'EOS' || true
set -u
export PATH="$HOME/.local/bin:$PATH"
fails=0
WHEEL_BASE="https://github.com/hydra-db/hydradb-cli/releases/download"

check() {
  # check <label> <expected version, or "fail:<text in the output>"> <command...>
  local label="$1" want="$2"; shift 2
  local out rc
  LAST_OUT=""
  out="$("$@" 2>&1)"; rc=$?
  case "$want" in
    fail:*)
      if [ "$rc" -ne 0 ] && case "$out" in *"${want#fail:}"*) true ;; *) false ;; esac; then
        echo "PASS $label (failed with: ${want#fail:})"
      else
        echo "FAIL $label: want a failure that says '${want#fail:}', got exit $rc:"
        fails=$((fails + 1))
      fi
      echo "$out" | sed 's/^/    /' | tail -8
      return
      ;;
  esac
  if [ "$rc" -ne 0 ]; then
    echo "FAIL $label: installer exit $rc"; echo "$out" | sed 's/^/    /' | tail -15
    fails=$((fails + 1)); return
  fi
  LAST_OUT="$out"
  local got
  got="$(hydradb --version 2>&1)" || { echo "FAIL $label: hydradb --version failed: $got"; fails=$((fails + 1)); return; }
  case "$got" in
    *"$want"*) echo "PASS $label ($got, $(printf '%s' "$out" | grep -o 'Installed successfully with [a-z-]*' | tail -1))" ;;
    *) echo "FAIL $label: want $want, got $got"; fails=$((fails + 1)) ;;
  esac
}

expect() {
  # expect <label> <condition command...>
  local label="$1"; shift
  if "$@"; then echo "PASS $label"; else echo "FAIL $label"; fails=$((fails + 1)); fi
}

VENV="$HOME/.local/share/hydradb-cli/venv"
UNRELATED='#!/bin/sh
echo some-other-tool 9.9'

case "$SCENARIO" in
  *-pyonly)
    check "install without pipx, venv or pip" "fail:sudo apt install python3-venv" bash /installer
    expect "a failed install leaves no venv" test ! -e "$VENV"
    exit "$fails"
    ;;
  slim-root-refuse)
    check "root without HYDRADB_CLI_ALLOW_ROOT stops" "fail:Do not run this with sudo" bash /installer
    expect "a refused root run writes nothing" test ! -e "$HOME/.local"
    exit "$fails"
    ;;
  slim-upgrade)
    # An old pip --user install, made the way the installer before the venv
    # method did it, must be upgraded in place and not shadowed by a venv.
    python3 -m pip install --user --disable-pip-version-check -q "${WHEEL_BASE}/v${OLD}/hydradb_cli-${OLD}-py3-none-any.whl" >/dev/null 2>&1
    expect "old pip --user install of $OLD is there" sh -c "hydradb --version | grep -q '$OLD'"
    check "upgrade an old pip --user install" "$LATEST" bash /installer
    expect "the upgrade made no second copy in a venv" test ! -e "$VENV"
    exit "$fails"
    ;;
  u24-venv-pipx)
    # A venv install whose Python broke (system Python upgraded), then pipx
    # was installed. The re-run must rebuild the venv, not switch to pipx.
    check "first install through the venv" "$LATEST" bash /installer
    ln -sfn /nonexistent "$VENV/bin/python"
    export PATH="/opt/pipx:$PATH"
    check "re-run with a broken venv and pipx present" "$LATEST" bash /installer
    expect "the venv was rebuilt" sh -c "printf '%s' \"\$1\" | grep -q 'Installed successfully with venv'" _ "$LAST_OUT"
    expect "pipx did not install a second copy" sh -c "! pipx list 2>/dev/null | grep -q hydradb-cli"
    exit "$fails"
    ;;
  u24-venv-other)
    # An unrelated ~/.local/bin/hydradb with the venv method: kept, and the
    # PATH hint never names the venv's bin directory.
    mkdir -p "$HOME/.local/bin"; printf '%s\n' "$UNRELATED" >"$HOME/.local/bin/hydradb"; chmod +x "$HOME/.local/bin/hydradb"
    out="$(bash /installer 2>&1)"; rc=$?
    echo "$out" | sed 's/^/    /' | tail -6
    expect "installer exit 0 with an unrelated hydradb (venv)" test "$rc" -eq 0
    expect "unrelated hydradb not changed" grep -q some-other-tool "$HOME/.local/bin/hydradb"
    expect "no PATH hint for the venv bin" sh -c "! printf '%s' \"\$1\" | grep -q 'venv/bin:'" _ "$out"
    expect "the venv copy works" sh -c "'$VENV/bin/hydradb' --version | grep -q '$LATEST'"
    exit "$fails"
    ;;
  u24-pipx-other)
    # pipx does not replace a file it did not make. The installer must not
    # call that a success.
    mkdir -p "$HOME/.local/bin"; printf '%s\n' "$UNRELATED" >"$HOME/.local/bin/hydradb"; chmod +x "$HOME/.local/bin/hydradb"
    check "pipx with an unrelated hydradb stops" "fail:is another file" bash /installer
    expect "unrelated hydradb not changed" grep -q some-other-tool "$HOME/.local/bin/hydradb"
    exit "$fails"
    ;;
  u22-pip-other)
    # pip --user writes its script over any file. Without FORCE the
    # installer must stop first; with FORCE it replaces the file.
    mkdir -p "$HOME/.local/bin"; printf '%s\n' "$UNRELATED" >"$HOME/.local/bin/hydradb"; chmod +x "$HOME/.local/bin/hydradb"
    check "pip --user with an unrelated hydradb stops" "fail:was not made by pip" bash /installer
    expect "unrelated hydradb not changed" grep -q some-other-tool "$HOME/.local/bin/hydradb"
    check "HYDRADB_CLI_FORCE=1 replaces it" "$LATEST" env HYDRADB_CLI_FORCE=1 bash /installer
    exit "$fails"
    ;;
esac

if [ "$(id -u)" = "0" ]; then
  export HYDRADB_CLI_ALLOW_ROOT=1
fi
check "fresh install of the latest release" "$LATEST" bash /installer
check "re-run (idempotent)" "$LATEST" bash /installer
check "re-run with HYDRADB_CLI_FORCE=1" "$LATEST" env HYDRADB_CLI_FORCE=1 bash /installer
check "pin HYDRADB_CLI_VERSION=$OLD" "$OLD" env HYDRADB_CLI_VERSION="$OLD" bash /installer
check "upgrade back to latest" "$LATEST" bash /installer
check "pin HYDRADB_CLI_VERSION=v$OLD" "$OLD" env HYDRADB_CLI_VERSION="v$OLD" bash /installer
check "upgrade back to latest again" "$LATEST" bash /installer
hydradb --help >/dev/null 2>&1 && echo "PASS hydradb --help" || { echo "FAIL hydradb --help"; fails=$((fails + 1)); }
exit "$fails"
EOS

latest_version() {
  local url
  url="$(curl -fsSLI -o /dev/null -w '%{url_effective}' https://github.com/hydra-db/hydradb-cli/releases/latest)"
  url="${url##*/}"
  echo "${url#v}"
}

run_scenario() {
  local name="$1"
  build_image "$name"
  docker run --rm \
    -v "${INSTALLER}:/installer:ro" \
    -e SCENARIO="$name" -e LATEST="$LATEST" -e OLD="$OLD_VERSION" \
    "hydradb-cli-install-test:${name}" bash -c "$STEPS"
}

main() {
  local scenarios=("$@") failed=()
  if [ "${#scenarios[@]}" -eq 0 ]; then
    scenarios=("${ALL_SCENARIOS[@]}")
  fi
  LATEST="${LATEST:-$(latest_version)}"
  echo "installer: ${INSTALLER}"
  echo "latest release: ${LATEST}, old release: ${OLD_VERSION}"

  for name in "${scenarios[@]}"; do
    scenario_image "$name" >/dev/null || { echo "unknown scenario: $name" >&2; exit 2; }
    echo "=== ${name}"
    if ! run_scenario "$name"; then
      failed+=("$name")
    fi
  done

  echo
  if [ "${#failed[@]}" -gt 0 ]; then
    echo "FAILED: ${failed[*]}"
    exit 1
  fi
  echo "ALL PASSED: ${scenarios[*]}"
}

main "$@"
