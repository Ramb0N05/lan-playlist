"""Installer tests (MOD-382/D-077): install.sh stops a running daemon BEFORE any
pip call and never starts/restarts/enables it; a failing stop aborts with exit 1
before anything is created. Stub-based: systemctl/pip/python3/logname/getent/sudo/
apt-get/dpkg are stubbed on a temp PATH, no root needed, no real system touched."""

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

# the installer is a Linux/systemd script (Git Bash stubs don't apply on Windows)
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="install.sh is Linux/systemd-only; runs in the ci daemon job")

REPO = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO / "daemon" / "install.sh"

SYSTEMCTL_STUB = """#!/bin/sh
echo "systemctl $*" >> "$STUB_LOG"
cmd="$1"
case "$cmd" in
  cat)
    if [ -f "$STUB_STATE/unit" ]; then cat "$STUB_STATE/unit"; exit 0; fi
    exit 1
    ;;
  is-active)
    [ -f "$STUB_STATE/active" ] && exit 0 || exit 1
    ;;
  stop)
    if [ -f "$STUB_STATE/stop-fails" ]; then exit 1; fi
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
"""

SUDO_STUB = """#!/bin/sh
echo "sudo $*" >> "$STUB_LOG"
[ "$1" = "-n" ] && shift
[ "$1" = "-u" ] && { shift 2; }
exec "$@"
"""

PYTHON3_STUB = """#!/bin/sh
echo "python3 $*" >> "$STUB_LOG"
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  for last; do :; done
  mkdir -p "$last/bin"
  printf '#!/bin/sh\\necho "pip $*" >> "$STUB_LOG"\\nexit 0\\n' > "$last/bin/pip"
  printf '#!/bin/sh\\necho "venv-python $*" >> "$STUB_LOG"\\nexit 0\\n' > "$last/bin/python"
  printf '#!/bin/sh\\nexit 0\\n' > "$last/bin/lan-playlist-daemon"
  chmod +x "$last/bin/pip" "$last/bin/python" "$last/bin/lan-playlist-daemon"
fi
exit 0
"""

LOGNAME_STUB = """#!/bin/sh
echo "testuser"
"""

GETENT_STUB = """#!/bin/sh
echo "testuser:x:1000:1000::$STUB_STATE/home:/bin/sh"
"""

ID_STUB = """#!/bin/sh
echo "id $*" >> "$STUB_LOG"
echo 1000
"""

NOOP_STUB = """#!/bin/sh
echo "STUBNAME $*" >> "$STUB_LOG"
exit 0
"""

STUBS = {
    "systemctl": SYSTEMCTL_STUB,
    "sudo": SUDO_STUB,
    "python3": PYTHON3_STUB,
    "logname": LOGNAME_STUB,
    "getent": GETENT_STUB,
    "id": ID_STUB,
    "apt-get": NOOP_STUB.replace("STUBNAME", "apt-get"),
    "dpkg": "#!/bin/sh\nexit 1\n",  # every package "missing" -> deps branch taken, but apt-get is a no-op stub
}


def make_stub(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text(body)
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture()
def harness(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        make_stub(bin_dir, name, body)
    state = tmp_path / "state"
    state.mkdir()
    (state / "home").mkdir()
    daemon_dir = tmp_path / "daemon"
    shutil.copytree(REPO / "daemon", daemon_dir, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build", "dist"))
    system_dir = tmp_path / "system"
    system_dir.mkdir()
    log = tmp_path / "calls.log"
    env = dict(os.environ)
    env.update({
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "STUB_LOG": str(log),
        "STUB_STATE": str(state),
        "LAN_PLAYLIST_DAEMON_VENV": str(tmp_path / "venv"),
        "LAN_PLAYLIST_DAEMON_CONFIG": str(tmp_path / "config.toml"),
        "LAN_PLAYLIST_UNIT_DST": str(system_dir / "lan-playlist-daemon.service"),
        "HOME": str(state / "home"),
    })
    env.pop("SUDO_USER", None)
    return {"env": env, "log": log, "state": state, "daemon_dir": daemon_dir, "tmp": tmp_path, "system_dir": system_dir}


def run_install(harness, scenario: str):
    """scenario: 'active' | 'active-stop-fails' | 'inactive' | 'no-unit'"""
    if scenario != "no-unit":
        (harness["state"] / "unit").write_text("[Service]\nExecStart=/bin/true\n")
    if scenario in ("active", "active-stop-fails"):
        (harness["state"] / "active").write_text("active")
    if scenario == "active-stop-fails":
        (harness["state"] / "stop-fails").write_text("1")
    return subprocess.run(
        ["bash", str(harness["daemon_dir"] / "install.sh")],
        env=harness["env"], capture_output=True, text=True, timeout=120,
    )


def log_lines(harness) -> list[str]:
    if not harness["log"].exists():
        return []
    return harness["log"].read_text().splitlines()


def test_active_service_is_stopped_before_any_pip_call(harness):
    """(a) service active -> systemctl stop runs BEFORE the first pip invocation."""
    r = run_install(harness, "active")
    assert r.returncode == 0, r.stderr
    lines = log_lines(harness)
    stop_idx = next(i for i, l in enumerate(lines) if l.startswith("sudo systemctl stop lan-playlist-daemon") or l == "systemctl stop lan-playlist-daemon")
    pip_idx = next(i for i, l in enumerate(lines) if l.startswith("pip "))
    assert stop_idx < pip_idx, f"stop must come before pip: {lines}"
    # is-active probe happens before the stop
    assert any("is-active" in l for l in lines[:stop_idx])


def test_install_never_starts_restarts_or_enables(harness):
    """(b) no start/restart/enable call during install (only stop/is-active/cat/daemon-reload)."""
    r = run_install(harness, "active")
    assert r.returncode == 0, r.stderr
    for line in log_lines(harness):
        assert not re.search(r"systemctl (start|restart|enable)\b", line), f"forbidden call: {line}"
    assert "intentionally left stopped" in r.stdout
    assert "sudo systemctl start lan-playlist-daemon" in r.stdout


def test_failing_stop_aborts_with_exit_1_before_pip(harness):
    """(c) active service + failing stop -> exit 1, red ERROR, before any pip call."""
    r = run_install(harness, "active-stop-fails")
    assert r.returncode == 1
    assert "ERROR" in r.stderr
    lines = log_lines(harness)
    assert any("stop" in l and "systemctl" in l for l in lines)
    assert not any(l.startswith("pip ") for l in lines), f"pip must not run: {lines}"
    # nothing created/overwritten: no venv, no unit, no config
    assert not (harness["tmp"] / "venv").exists()
    assert not (harness["system_dir"] / "lan-playlist-daemon.service").exists()
    assert not (harness["tmp"] / "config.toml").exists()


def test_no_unit_installed_means_no_stop(harness):
    """(d) no unit installed (no unit file, systemctl cat fails) -> no stop invoked."""
    r = run_install(harness, "no-unit")
    assert r.returncode == 0, r.stderr
    lines = log_lines(harness)
    assert not any("systemctl stop" in l or l.endswith(" systemctl stop lan-playlist-daemon") for l in lines), lines
    assert any(l.startswith("pip ") for l in lines)  # install proceeded


def test_inactive_unit_means_no_stop(harness):
    r = run_install(harness, "inactive")
    assert r.returncode == 0, r.stderr
    assert not any("stop lan-playlist-daemon" in l for l in log_lines(harness))


def test_install_sh_syntax():
    r = subprocess.run(["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_b10_unit_template_killmode_mixed(harness):
    """B10: the unit template sets KillMode=mixed (only the main process gets
    SIGTERM, the Spotify child survives a daemon stop) and install.sh's sed does
    not rewrite it away - the installed unit keeps KillMode=mixed."""
    unit_src = (REPO / "daemon" / "lan-playlist-daemon.service").read_text()
    service = unit_src.split("[Service]", 1)[1]
    assert re.search(r"^KillMode=mixed$", service, re.M), service
    assert re.search(r"^TimeoutStopSec=15$", service, re.M), service
    # install.sh must not touch KillMode
    install = INSTALL_SH.read_text()
    assert "KillMode" not in install
    # end-to-end through the installer: the generated unit retains KillMode=mixed
    r = run_install(harness, "inactive")
    assert r.returncode == 0, r.stderr
    installed = (harness["system_dir"] / "lan-playlist-daemon.service").read_text()
    assert re.search(r"^KillMode=mixed$", installed, re.M), installed


def test_d621_installed_unit_has_no_daemon_env_or_environmentfile(harness):
    """D-621/ENV-1: the daemon reads its TOML config from fixed search paths - the
    generated systemd unit must not set DAEMON_CONFIG or an EnvironmentFile for it."""
    r = run_install(harness, "inactive")
    assert r.returncode == 0, r.stderr
    installed = (harness["system_dir"] / "lan-playlist-daemon.service").read_text()
    assert "DAEMON_CONFIG" not in installed, installed
    assert not re.search(r"^EnvironmentFile=", installed, re.M), installed
    # config template contains all documented keys and no env-based comments
    cfg = (harness["tmp"] / "config.toml").read_text()
    for key in (
        "app_url", "device_token", "spotify_executable_path", "restart_on_exit",
        "listener_port", "heartbeat_interval_sec", "waveform_latency_compensation_ms",
        "alsa_ring_buffer_latency_factor", "waveform_latency_mode", "waveform_auto_latency",
        "plugins_dir", "plugins_enabled", "allow_unsigned", "signing_pubkey",
    ):
        assert key in cfg, key
