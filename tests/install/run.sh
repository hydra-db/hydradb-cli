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
# normal user. Scenario names: <distro>-<what is installed>.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
INSTALLER="${INSTALLER:-${HERE}/../../install.sh}"
INSTALLER="$(cd "$(dirname "$INSTALLER")" && pwd)/$(basename "$INSTALLER")"
# An older release that has a wheel, used to check pinning and upgrades.
OLD_VERSION="${OLD_VERSION:-0.1.1}"

ALL_SCENARIOS=(
  u24-pip u24-pip-venv u24-pipx u24-pyonly
  u22-pip u22-pipx
  d12-pip d12-pipx
  fedora-pip fedora-pipx
  slim slim-upgrade
)

scenario_image() {
  case "$1" in
    u24-*) echo "ubuntu:24.04" ;;
    u22-*) echo "ubuntu:22.04" ;;
    d12-*) echo "debian:12" ;;
    fedora-*) echo "fedora:latest" ;;
    slim | slim-upgrade) echo "python:3.12-slim" ;;
    *) return 1 ;;
  esac
}

scenario_packages() {
  case "$1" in
    *-pip) echo "python3 python3-pip" ;;
    *-pip-venv) echo "python3 python3-pip python3-venv" ;;
    *-pipx) echo "python3 pipx" ;;
    *-pyonly) echo "python3" ;;
    slim | slim-upgrade) echo "" ;;
    *) return 1 ;;
  esac
}

build_image() {
  local name="$1" base packages install
  base="$(scenario_image "$name")"
  packages="$(scenario_packages "$name")"
  case "$base" in
    fedora:*) install="dnf install -y -q ${packages} shadow-utils && dnf clean all" ;;
    *) install="apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ca-certificates curl ${packages} >/dev/null && rm -rf /var/lib/apt/lists/*" ;;
  esac
  printf 'FROM %s\nRUN %s\nRUN useradd -m u\nUSER u\nWORKDIR /home/u\n' "$base" "$install" |
    docker build -q -t "hydradb-cli-install-test:${name}" - >/dev/null
}

# The steps run inside the container as user `u`. PATH includes ~/.local/bin,
# as it would for a user who followed the installer's PATH hint.
read -r -d '' STEPS <<'EOS' || true
set -u
export PATH="$HOME/.local/bin:$PATH"
fails=0

check() {
  # check <label> <expected version or "fail"> <command...>
  local label="$1" want="$2"; shift 2
  local out rc
  out="$("$@" 2>&1)"; rc=$?
  if [ "$want" = "fail" ]; then
    if [ "$rc" -ne 0 ] && printf '%s' "$out" | grep -q "install pipx"; then
      echo "PASS $label (failed with install help)"
      echo "$out" | sed 's/^/    /' | tail -8
    else
      echo "FAIL $label: want a failure that names pipx, got exit $rc:"
      echo "$out" | sed 's/^/    /' | tail -8
      fails=$((fails + 1))
    fi
    return
  fi
  if [ "$rc" -ne 0 ]; then
    echo "FAIL $label: installer exit $rc"; echo "$out" | sed 's/^/    /' | tail -15
    fails=$((fails + 1)); return
  fi
  local got
  got="$(hydradb --version 2>&1)" || { echo "FAIL $label: hydradb --version failed: $got"; fails=$((fails + 1)); return; }
  case "$got" in
    *"$want"*) echo "PASS $label ($got, $(printf '%s' "$out" | grep -o 'Installed successfully with [a-z-]*' | tail -1))" ;;
    *) echo "FAIL $label: want $want, got $got"; fails=$((fails + 1)) ;;
  esac
}

if [ "$EXPECT" = "fail" ]; then
  check "install without pipx, venv or pip" fail bash /installer
  if [ -e "$HOME/.local/share/hydradb-cli/venv" ]; then
    echo "FAIL a failed install left $HOME/.local/share/hydradb-cli/venv"; fails=$((fails + 1))
  fi
  exit "$fails"
fi

if [ "$SCENARIO" = "slim-upgrade" ]; then
  # An install made by the published installer must be upgraded in place,
  # not shadowed by a second copy.
  curl -fsSL https://cli.hydradb.com/install | HYDRADB_CLI_VERSION="$OLD" bash >/dev/null 2>&1
  check "upgrade an install made by the published installer" "$LATEST" bash /installer
  if [ -e "$HOME/.local/share/hydradb-cli/venv" ]; then
    echo "FAIL the upgrade made a second copy in ~/.local/share/hydradb-cli/venv"; fails=$((fails + 1))
  fi
  exit "$fails"
fi

check "fresh install of the latest release" "$LATEST" bash /installer
check "re-run (idempotent)" "$LATEST" bash /installer
check "re-run with HYDRADB_CLI_FORCE=1" "$LATEST" env HYDRADB_CLI_FORCE=1 bash /installer
check "pin HYDRADB_CLI_VERSION=$OLD" "$OLD" env HYDRADB_CLI_VERSION="$OLD" bash /installer
check "upgrade back to latest" "$LATEST" bash /installer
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
  local name="$1" expect=pass
  case "$name" in *-pyonly) expect=fail ;; esac
  build_image "$name"
  docker run --rm \
    -v "${INSTALLER}:/installer:ro" \
    -e SCENARIO="$name" -e EXPECT="$expect" -e LATEST="$LATEST" -e OLD="$OLD_VERSION" \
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
