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
  u24-venv-userdir u24-venv-homevenv u24-venv-pipuser u24-venv-pipconf
  u24-venv-oldpip u24-offline u24-venv-replaced u24-venv-nopip
  u22-pip u22-pipx u22-pip-other u22-pipx-link
  d12-pip d12-pipx
  fedora-pip fedora-pipx
  slim slim-upgrade slim-root slim-root-refuse
  u24-pipx-blocked u24-pipx-blocked-novenv u22-pipx-blocked
  u24-pipx-fails u24-pipx-otherhome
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
    u24-venv-other | u24-venv-userdir | u24-venv-homevenv) echo "python3 python3-venv" ;;
    u24-venv-pipuser | u24-venv-pipconf | u24-venv-oldpip | u24-offline) echo "python3 python3-venv" ;;
    u24-venv-replaced | u24-venv-nopip) echo "python3 python3-venv" ;;
    u22-pip-other) echo "python3 python3-pip" ;;
    *-pip) echo "python3 python3-pip" ;;
    *-pip-venv) echo "python3 python3-pip python3-venv" ;;
    *-pipx | *-pipx-other | *-pipx-link) echo "python3 pipx" ;;
    u24-pipx-blocked-novenv) echo "python3 pipx" ;;
    *-pipx-blocked | u24-pipx-fails | u24-pipx-otherhome) echo "python3 python3-venv pipx" ;;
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
    # A shared pipx home that belongs to root.
    *-pipx-blocked) extra="RUN mkdir -p /opt/shared/bin\n" ;;
    # pipx on Debian depends on python3-venv, so the venv modules are removed
    # by hand, and there is no pip: no method is left.
    u24-pipx-blocked-novenv) extra="RUN mkdir -p /opt/shared/bin && rm -rf /usr/lib/python3*/ensurepip /usr/lib/python3*/venv\n" ;;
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
  out="$("$@" 2>&1)"; rc=$?
  LAST_OUT="$out"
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
    # As in a container: root, no sudo. The message must show where the flag
    # goes, and must not talk about sudo.
    check "root without HYDRADB_CLI_ALLOW_ROOT stops" "fail:| HYDRADB_CLI_ALLOW_ROOT=1 bash" bash /installer
    expect "the container refusal does not say sudo" sh -c "! printf '%s' \"\$1\" | grep -qi sudo" _ "$LAST_OUT"
    expect "the container refusal names ENV for a Dockerfile" sh -c "printf '%s' \"\$1\" | grep -q 'ENV HYDRADB_CLI_ALLOW_ROOT=1'" _ "$LAST_OUT"
    # Through sudo, it says to run as the user, without sudo.
    check "root through sudo stops" "fail:without sudo" env SUDO_USER=u bash /installer
    # Without the id command, the root check must still work.
    mv /usr/bin/id /usr/bin/id.hidden
    check "root without the id command stops" "fail:HYDRADB_CLI_ALLOW_ROOT=1" bash /installer
    mv /usr/bin/id.hidden /usr/bin/id
    expect "a refused root run writes nothing" test ! -e "$HOME/.local"
    exit "$fails"
    ;;
  slim-root)
    # Run first with a PATH that has no ~/.local/bin, as a Dockerfile RUN
    # line has: the hint must name ENV PATH, not only ~/.bashrc.
    out="$(env HYDRADB_CLI_ALLOW_ROOT=1 PATH=/usr/local/bin:/usr/bin:/bin bash /installer 2>&1)"; rc=$?
    echo "$out" | sed 's/^/    /' | tail -8
    expect "root install exit 0" test "$rc" -eq 0
    expect "root PATH hint names ENV PATH for a Dockerfile" sh -c "printf '%s' \"\$1\" | grep -qF 'ENV PATH=\"/root/.local/bin:\$PATH\"'" _ "$out"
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
    # Without this, the next check would pass also when pipx cannot run.
    expect "pipx is on PATH and runs" pipx --version
    expect "pipx did not install a second copy" sh -c "! pipx list 2>/dev/null | grep -q hydradb-cli"
    # The user deletes the venv (and with it the marker inside it). The
    # installer now uses pipx and does not make the venv again.
    rm -rf "$VENV"
    check "re-run with the venv deleted uses pipx" "$LATEST" bash /installer
    expect "the switch was to pipx" sh -c "printf '%s' \"\$1\" | grep -q 'Installed successfully with pipx'" _ "$LAST_OUT"
    expect "no venv or marker is made again" test ! -e "$VENV"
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
    check "pipx with an unrelated hydradb stops" "fail:HYDRADB_CLI_FORCE=1" bash /installer
    expect "unrelated hydradb not changed" grep -q some-other-tool "$HOME/.local/bin/hydradb"
    expect "pipx was not run" sh -c "! pipx list 2>/dev/null | grep -q hydradb-cli"
    # A second plain run must not replace the file either.
    check "a second run with the unrelated hydradb stops again" "fail:HYDRADB_CLI_FORCE=1" bash /installer
    expect "unrelated hydradb still not changed" grep -q some-other-tool "$HOME/.local/bin/hydradb"
    check "HYDRADB_CLI_FORCE=1 replaces it" "$LATEST" env HYDRADB_CLI_FORCE=1 bash /installer
    exit "$fails"
    ;;
  u24-venv-userdir)
    # A directory of the user's own at the default venv path. The installer
    # must stop and delete nothing.
    mkdir -p "$VENV"; echo keep >"$VENV/notes.txt"
    check "a user directory at the venv path stops the install" "fail:was not made by this installer" bash /installer
    expect "the user's file is still there" grep -q keep "$VENV/notes.txt"
    expect "no marker was written" test ! -e "$VENV/.installed-by-hydradb-cli-installer"
    # A failed pip in a venv that this run made removes that venv.
    rm -rf "$HOME/.local/share/hydradb-cli"
    check "pip fails (no package index)" "fail:pip could not install" env PIP_INDEX_URL=http://127.0.0.1:9/simple PIP_RETRIES=0 bash /installer
    expect "the venv that the failed run made is removed" test ! -e "$HOME/.local/share/hydradb-cli"
    exit "$fails"
    ;;
  u24-venv-homevenv)
    # HYDRADB_CLI_HOME=$HOME puts the venv path at ~/venv, a common name for
    # a venv of the user's own. It must not be changed, used or deleted.
    python3 -m venv "$HOME/venv"; echo keep >"$HOME/venv/MYFILE"
    check "a user venv that works stops the install" "fail:was not made by this installer" env HYDRADB_CLI_HOME="$HOME" bash /installer
    expect "nothing was installed into the user's venv" test ! -e "$HOME/venv/bin/hydradb"
    # The same venv with a broken Python, and pip that cannot reach an index.
    ln -sfn /nonexistent "$HOME/venv/bin/python"
    check "a user venv with a broken Python stops the install" "fail:was not made by this installer" env HYDRADB_CLI_HOME="$HOME" PIP_INDEX_URL=http://127.0.0.1:9/simple PIP_RETRIES=0 bash /installer
    expect "the user's venv is still there" grep -q keep "$HOME/venv/MYFILE"
    expect "no marker in the user's venv" test ! -e "$HOME/venv/.installed-by-hydradb-cli-installer"
    exit "$fails"
    ;;
  u24-venv-pipuser)
    # PIP_USER=1 in the environment must not break the venv method.
    export PIP_USER=1
    check "install with PIP_USER=1 exported" "$LATEST" bash /installer
    check "re-run with PIP_USER=1 and HYDRADB_CLI_FORCE=1" "$LATEST" env HYDRADB_CLI_FORCE=1 bash /installer
    exit "$fails"
    ;;
  u24-venv-pipconf)
    # `user = true` in pip.conf must not break the venv method.
    mkdir -p "$HOME/.config/pip"; printf '[install]\nuser = true\n' >"$HOME/.config/pip/pip.conf"
    check "install with pip.conf user = true" "$LATEST" bash /installer
    check "re-run with pip.conf user = true and HYDRADB_CLI_FORCE=1" "$LATEST" env HYDRADB_CLI_FORCE=1 bash /installer
    exit "$fails"
    ;;
  u24-venv-oldpip)
    # An old pip --user copy of hydradb-cli for a Python that is gone (the
    # user upgraded Ubuntu). It is ours, not "another program": the
    # installer keeps it and prints the exact uninstall command.
    mkdir -p "$HOME/.local/bin"
    printf '%s\n' '#!/usr/bin/python3.10' '# -*- coding: utf-8 -*-' 'import re' 'import sys' 'from hydradb_cli.main import app' "if __name__ == '__main__':" '    sys.exit(app())' >"$HOME/.local/bin/hydradb"
    chmod +x "$HOME/.local/bin/hydradb"
    out="$(bash /installer 2>&1)"; rc=$?
    echo "$out" | sed 's/^/    /' | tail -10
    expect "installer exit 0 with an old pip --user copy" test "$rc" -eq 0
    expect "it is named as an older hydradb-cli" sh -c "printf '%s' \"\$1\" | grep -q 'is an older hydradb-cli that pip install --user made'" _ "$out"
    expect "it shows the exact uninstall command" sh -c "printf '%s' \"\$1\" | grep -qF '/usr/bin/python3.10 -m pip uninstall hydradb-cli'" _ "$out"
    expect "it is not called another program" sh -c "! printf '%s' \"\$1\" | grep -q 'another program'" _ "$out"
    expect "the old copy was not changed" grep -q 'python3.10' "$HOME/.local/bin/hydradb"
    exit "$fails"
    ;;
  u24-offline)
    # No network (docker --network none). A network error must be reported as
    # one, not as a missing version, and nothing may be written.
    check "pinned install with no network" "fail:Could not reach GitHub" env HYDRADB_CLI_VERSION="$LATEST" bash /installer
    expect "it does not say the version is missing" sh -c "! printf '%s' \"\$1\" | grep -q 'No wheel found'" _ "$LAST_OUT"
    check "latest install with no network" "fail:Could not find the latest release" bash /installer
    expect "an offline run writes nothing" test ! -e "$HOME/.local/share/hydradb-cli"
    exit "$fails"
    ;;
  u24-venv-replaced)
    # The user deletes the installer's venv and puts a directory of their own
    # at that path, with a broken Python. No marker of ours may vouch for it,
    # so a re-run must not clear it.
    check "first install through the venv" "$LATEST" bash /installer
    rm -rf "$VENV"; mkdir -p "$VENV/bin"; echo keep >"$VENV/SENTINEL"; ln -s /nonexistent "$VENV/bin/python"
    check "a replaced venv directory stops the install" "fail:was not made by this installer" bash /installer
    expect "the user's file is still there" grep -q keep "$VENV/SENTINEL"
    # A link at the venv path is not used, even to a directory with a marker.
    rm -rf "$VENV"; mkdir -p "$HOME/elsewhere"; touch "$HOME/elsewhere/.installed-by-hydradb-cli-installer"; ln -s "$HOME/elsewhere" "$VENV"
    check "a link at the venv path stops the install" "fail:is a link" bash /installer
    expect "the link target is not changed" test ! -e "$HOME/elsewhere/bin"
    rm -f "$VENV"
    # The documented uninstall removes only the venv and the link, and keeps
    # other files in the installer's directory.
    check "install again" "$LATEST" bash /installer
    echo keep >"$HOME/.local/share/hydradb-cli/OTHER"
    d="${XDG_DATA_HOME:-$HOME/.local/share}/hydradb-cli"
    [ "$(readlink ~/.local/bin/hydradb)" = "$d/venv/bin/hydradb" ] && rm ~/.local/bin/hydradb
    [ -f "$d/venv/.installed-by-hydradb-cli-installer" ] && rm -rf -- "$d/venv"
    rmdir -- "$d" 2>/dev/null
    expect "uninstall removed the link" test ! -e "$HOME/.local/bin/hydradb"
    expect "uninstall removed the venv" test ! -e "$VENV"
    expect "uninstall kept the other file" grep -q keep "$HOME/.local/share/hydradb-cli/OTHER"
    exit "$fails"
    ;;
  u24-venv-nopip)
    # A venv that was made with --without-pip and filled by a system pip that
    # is gone now. ensurepip is there (python3-venv), so the re-run must give
    # the venv its own pip and upgrade, not stop on the missing system pip.
    python3 -m venv "$HOME/tool"
    python3 -m venv --without-pip "$VENV"
    "$HOME/tool/bin/python" -m pip --disable-pip-version-check -q --python "$VENV/bin/python" install "${WHEEL_BASE}/v${OLD}/hydradb_cli-${OLD}-py3-none-any.whl" >/dev/null 2>&1
    touch "$VENV/.installed-by-hydradb-cli-installer"
    mkdir -p "$HOME/.local/bin"; ln -s "$VENV/bin/hydradb" "$HOME/.local/bin/hydradb"
    rm -rf "$HOME/tool"
    expect "the venv has $OLD and no pip" sh -c "hydradb --version | grep -q '$OLD' && ! '$VENV/bin/python' -m pip --version >/dev/null 2>&1"
    expect "there is no system pip" sh -c "! python3 -m pip --version >/dev/null 2>&1"
    check "upgrade a venv that has no pip" "$LATEST" bash /installer
    exit "$fails"
    ;;
  u22-pipx-link)
    # pipx 1.0.0 has no `pipx environment`. A custom PIPX_BIN_DIR must still
    # be found, for the collision check and for the final check.
    expect "pipx environment is not there (pipx 1.0.0)" sh -c "! pipx environment --value PIPX_BIN_DIR >/dev/null 2>&1"
    out="$(env PIPX_BIN_DIR="$HOME/bin" bash /installer 2>&1)"; rc=$?
    echo "$out" | sed 's/^/    /' | tail -6
    expect "install with PIPX_BIN_DIR=~/bin exit 0" test "$rc" -eq 0
    expect "the command is in ~/bin" sh -c "'$HOME/bin/hydradb' --version | grep -q '$LATEST'"
    pipx uninstall hydradb-cli >/dev/null 2>&1
    # A link to another program, after an install with pipx. pipx is there
    # and has the package, but the link is not into its venv: a re-run must
    # not pass --force to pipx and replace the link.
    check "install with pipx" "$LATEST" bash /installer
    mkdir -p "$HOME/other"; printf '%s\n' "$UNRELATED" >"$HOME/other/tool"; chmod +x "$HOME/other/tool"
    ln -sfn "$HOME/other/tool" "$HOME/.local/bin/hydradb"
    check "a re-run with an unrelated link stops" "fail:HYDRADB_CLI_FORCE=1" bash /installer
    expect "the unrelated link is not changed" test "$(readlink "$HOME/.local/bin/hydradb")" = "$HOME/other/tool"
    check "HYDRADB_CLI_FORCE=1 replaces it" "$LATEST" env HYDRADB_CLI_FORCE=1 bash /installer
    exit "$fails"
    ;;
  *-pipx-blocked)
    # PIPX_HOME or PIPX_BIN_DIR of another user: no traceback, a venv instead.
    for vars in "PIPX_HOME=/opt/shared" "PIPX_BIN_DIR=/opt/shared/bin" "PIPX_HOME=/opt/shared PIPX_BIN_DIR=/opt/shared/bin"; do
      # shellcheck disable=SC2086 # two assignments, split on purpose.
      check "install with $vars" "$LATEST" env $vars bash /installer
      expect "the venv method was used" sh -c "printf '%s' \"\$1\" | grep -q 'Installed successfully with venv'" _ "$LAST_OUT"
      expect "the output names the directory" sh -c "printf '%s' \"\$1\" | grep -q 'cannot write to its directory /opt/shared'" _ "$LAST_OUT"
      expect "no traceback" sh -c "! printf '%s' \"\$1\" | grep -q Traceback" _ "$LAST_OUT"
      expect "pipx installed nothing" sh -c "! pipx list 2>/dev/null | grep -q hydradb-cli"
      # shellcheck disable=SC2086
      check "re-run with $vars" "$LATEST" env $vars bash /installer
      rm -rf "$HOME/.local"
    done
    # A package in a pipx home that became read-only: stop, no second copy.
    check "install $OLD in a pipx home" "$OLD" env PIPX_HOME="$HOME/ro" HYDRADB_CLI_VERSION="$OLD" bash /installer
    chmod a-w "$HOME/ro" "$HOME/ro/venvs"
    check "an update in a read-only pipx home stops" "fail:pipx already has hydradb-cli" env PIPX_HOME="$HOME/ro" bash /installer
    expect "no second copy in a venv" test ! -e "$VENV"
    chmod u+w "$HOME/ro" "$HOME/ro/venvs"
    rm -rf "$HOME/.local" "$HOME/ro"
    check "writable pipx directories still use pipx" "$LATEST" env PIPX_HOME="$HOME/new/pipx" PIPX_BIN_DIR="$HOME/.local/bin" bash /installer
    expect "the pipx method was used" sh -c "printf '%s' \"\$1\" | grep -q 'Installed successfully with pipx'" _ "$LAST_OUT"
    exit "$fails"
    ;;
  u24-pipx-blocked-novenv)
    check "a blocked pipx and no other method stops" "fail:pipx cannot be used" env PIPX_HOME=/opt/shared bash /installer
    expect "the help names the variables" sh -c "printf '%s' \"\$1\" | grep -q 'set PIPX_HOME and PIPX_BIN_DIR to directories that you own'" _ "$LAST_OUT"
    expect "no traceback" sh -c "! printf '%s' \"\$1\" | grep -q Traceback" _ "$LAST_OUT"
    exit "$fails"
    ;;
  u24-pipx-fails)
    # A pipx that installs the package and then exits 1, as it does when only
    # the link fails.
    mkdir "$HOME/shim"
    printf '%s\n' '#!/bin/sh' '[ "$1 $FAIL" = "uninstall install uninstall" ] && exit 1' '/usr/bin/pipx "$@"' 'rc=$?' 'case " $FAIL " in *" $1 "*) exit 1 ;; esac' 'exit $rc' >"$HOME/shim/pipx"
    chmod +x "$HOME/shim/pipx"
    check "pipx fails, the venv is used" "$LATEST" env FAIL=install PATH="$HOME/shim:$PATH" bash /installer
    expect "the venv method was used" sh -c "printf '%s' \"\$1\" | grep -q 'Installed successfully with venv'" _ "$LAST_OUT"
    expect "pipx keeps no partial install" sh -c "! pipx list 2>/dev/null | grep -q hydradb-cli"
    rm -rf "$HOME/.local"
    check "a cleanup that fails stops" "fail:left a partial install" env FAIL="install uninstall" PATH="$HOME/shim:$PATH" bash /installer
    expect "no second copy next to the partial install" test ! -e "$VENV"
    # An update that fails must stop, and must not make a second copy.
    rm -rf "$HOME/.local"
    check "install with pipx" "$LATEST" bash /installer
    check "a failed pipx update stops" "fail:pipx could not update" env FAIL=install PATH="$HOME/shim:$PATH" bash /installer
    # A listing that fails must not look like "not installed": the package
    # that was there before must stay.
    check "a failed update with a failed listing stops" "fail:pipx could not update" env FAIL="install list" PATH="$HOME/shim:$PATH" bash /installer
    expect "the package is still there" sh -c "hydradb --version | grep -q '$LATEST'"
    expect "no second copy in a venv" test ! -e "$VENV"
    exit "$fails"
    ;;
  u24-pipx-otherhome)
    # ~/.local/bin/hydradb from another pipx home: name that home and version.
    other="$HOME/o'ther"
    check "install $OLD in another pipx home" "$OLD" env PIPX_HOME="$other" HYDRADB_CLI_VERSION="$OLD" bash /installer
    # The installer must read the version without running that command.
    mv "$other/venvs/hydradb-cli/bin/hydradb" "$HOME/real"
    printf '#!/bin/sh\ntouch "%s/was-run"\n' "$HOME" >"$other/venvs/hydradb-cli/bin/hydradb"
    chmod +x "$other/venvs/hydradb-cli/bin/hydradb"
    check "the default pipx home stops" "fail:hydradb-cli ($OLD) that pipx installed in another pipx home, $other." bash /installer
    expect "the other command was not run" test ! -e "$HOME/was-run"
    mv "$HOME/real" "$other/venvs/hydradb-cli/bin/hydradb"
    expect "the old copy is not changed" sh -c "hydradb --version | grep -q '$OLD'"
    # Run the assignment from the message, to check its quoting.
    assignment="$(printf '%s' "$LAST_OUT" | sed -n 's/.*| \(PIPX_HOME=.*\) bash$/\1/p')"
    check "the command from the message updates it" "$LATEST" bash -c "$assignment bash /installer"
    expect "the update used the other pipx home" sh -c "ls -d \"\$1\"/venvs/hydradb-cli/lib/python*/site-packages/hydradb_cli-$LATEST.dist-info >/dev/null" _ "$other"
    check "HYDRADB_CLI_FORCE=1 replaces the link" "$LATEST" env HYDRADB_CLI_FORCE=1 bash /installer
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
if [ "$SCENARIO" = bash32 ]; then
  # bash:3.2 plus apk could one day pull a newer bash; check the shell under test.
  expect "bash is 3.2" bash -c 'case "$BASH_VERSION" in 3.2*) exit 0 ;; esac; echo "bash is $BASH_VERSION"; exit 1'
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
  local name="$1" network=()
  # run_scenario is called under `if !`, so set -e does not stop it here.
  build_image "$name" || return $?
  case "$name" in
    u24-offline) network=(--network none) ;;
  esac
  docker run --rm ${network[@]+"${network[@]}"} \
    -v "${INSTALLER}:/installer:ro" \
    -e SCENARIO="$name" -e LATEST="$LATEST" -e OLD="$OLD_VERSION" -e DO_NOT_TRACK=1 \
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
