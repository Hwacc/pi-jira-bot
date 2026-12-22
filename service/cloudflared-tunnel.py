"""Pi Jira Bot service: keep cloudflared tunnel + bitbucket adapter alive.

Bitbucket webhook ingress (same host):
  Bitbucket → cloudflared → :8787 adapter → Pi QQ bot proactive turn

Health model (why this is not just a pid check):
  A cloudflared process can stay alive with a dead edge connection: `tunnel info`
  then reports "does not have any active connection". Pid-liveness therefore lies.
  We ask the edge for a live connector instead, and restart the tunnel when it is
  missing. A watchdog thread re-checks every CLOUDFLARED_WATCHDOG_INTERVAL seconds
  while the gateway runs.

Environment variables (optional; also read from ~/.pi/jira-bot/.env (or $PI_JIRA_BOT_HOME/.env)):
  CLOUDFLARED_BIN           — explicit cloudflared binary (else PATH, else
                              %LOCALAPPDATA%/cloudflared/cloudflared.exe)
  CLOUDFLARED_TUNNEL        — tunnel name (default: hermes-jira)
  CLOUDFLARED_CONFIG        — path to config.yml (default: ~/.cloudflared/config.yml)
  CLOUDFLARED_PID_FILE      — tunnel pid file (default: $PI_JIRA_BOT_HOME/cloudflared-tunnel.pid)
  ADAPTER_PID_FILE          — adapter pid file (default: $PI_JIRA_BOT_HOME/bitbucket-adapter.pid)
  CLOUDFLARED_STARTUP_GRACE — seconds to wait before declaring start success (default: 2)
  CLOUDFLARED_CONNECT_WAIT  — seconds to wait for a live connector after start (default: 30)
  CLOUDFLARED_HEALTH_TIMEOUT— timeout for `tunnel info` (default: 25)
  CLOUDFLARED_WATCHDOG_INTERVAL — watchdog period in seconds (default: 600, 0 = off)
  ADAPTER_PORT              — adapter port to probe (default: 8787)
  JIRA_BOT_DIR              — pi-jira-bot repo (default: this repo)
  BITBUCKET_WEBHOOK_SECRET / PI_QQBOT_PROACTIVE_DIR — adapter
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

DEFAULT_TUNNEL = "hermes-jira"  # existing tunnel name kept for continuity
TUNNEL = os.environ.get("CLOUDFLARED_TUNNEL", DEFAULT_TUNNEL)
CONFIG = os.environ.get(
    "CLOUDFLARED_CONFIG",
    str(Path.home() / ".cloudflared" / "config.yml"),
)
_BOT_HOME = Path(os.environ.get("PI_JIRA_BOT_HOME") or (Path.home() / ".pi" / "jira-bot"))
_BOT_HOME.mkdir(parents=True, exist_ok=True)

PID_FILE = Path(
    os.environ.get(
        "CLOUDFLARED_PID_FILE",
        str(_BOT_HOME / "cloudflared-tunnel.pid"),
    )
)
ADAPTER_PID_FILE = Path(
    os.environ.get(
        "ADAPTER_PID_FILE",
        str(_BOT_HOME / "bitbucket-adapter.pid"),
    )
)
LOG_FILE = PID_FILE.with_suffix(".log")
ADAPTER_LOG_FILE = ADAPTER_PID_FILE.with_suffix(".log")
STARTUP_GRACE_SEC = float(os.environ.get("CLOUDFLARED_STARTUP_GRACE", "2"))
CONNECT_WAIT_SEC = float(os.environ.get("CLOUDFLARED_CONNECT_WAIT", "30"))
HEALTH_TIMEOUT_SEC = float(os.environ.get("CLOUDFLARED_HEALTH_TIMEOUT", "25"))
WATCHDOG_INTERVAL_SEC = float(os.environ.get("CLOUDFLARED_WATCHDOG_INTERVAL", "600"))
ADAPTER_PORT = int(os.environ.get("ADAPTER_PORT", "8787"))
JIRA_BOT_DIR = Path(
    os.environ.get("JIRA_BOT_DIR", str(Path(__file__).resolve().parent.parent))
)

_CONNECTOR_ROW = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\s+20\d\d-"
)
_WATCHDOG_LOCK = threading.Lock()
_WATCHDOG_STARTED = False


def _load_dotenv() -> None:
    """Ensure webhook secrets exist even if hook env is sparse."""
    candidates = [
        _BOT_HOME / ".env",
        Path.home() / ".pi" / "jira-bot" / ".env",
    ]
    for p in candidates:
        if not p.is_file():
            continue
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
        except OSError:
            pass
        return


def _cloudflared_bin() -> str | None:
    """Explicit binary → PATH → user-local install (Program Files needs admin)."""
    explicit = os.environ.get("CLOUDFLARED_BIN")
    if explicit and os.path.isfile(explicit):
        return explicit
    found = shutil.which("cloudflared")
    if found:
        return found
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "cloudflared"
    for name in ("cloudflared.exe", "cloudflared"):
        cand = local / name
        if cand.is_file():
            return str(cand)
    return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid(path: Path) -> int | None:
    try:
        if path.is_file():
            return int(path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        pass
    return None


def _write_pid(path: Path, pid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(pid), encoding="utf-8")


def _clear_pid(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _log_tail(path: Path, max_bytes: int = 800) -> str:
    try:
        data = path.read_bytes()
        if len(data) > max_bytes:
            data = data[-max_bytes:]
        return data.decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _popen_kwargs() -> dict:
    """Detach so a brief gateway recycle does not instantly kill children."""
    if sys.platform == "win32":
        # CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
        return {"creationflags": 0x00000200 | 0x00000008}
    return {"start_new_session": True}


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ── tunnel health ───────────────────────────────────────────────────────────


def _tunnel_health(cloudflared: str) -> tuple[bool, str]:
    """(healthy, detail) — asks the edge whether a connector is registered."""
    try:
        res = subprocess.run(
            [cloudflared, "tunnel", "info", TUNNEL],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=HEALTH_TIMEOUT_SEC,
        )
    except Exception as e:  # noqa: BLE001 - any failure means "not healthy"
        return False, f"tunnel info failed: {e}"
    out = f"{res.stdout or ''}{res.stderr or ''}"
    low = out.lower()
    if "does not have any active connection" in low:
        return False, "no active connection"
    if res.returncode != 0:
        return False, f"tunnel info rc={res.returncode}"
    if not _CONNECTOR_ROW.search(out):
        return False, "no connector row"
    return True, "active connection"


def _tunnel_pids() -> list[int]:
    """Pids of cloudflared processes running *this* tunnel name."""
    pids: list[int] = []
    scanned = False
    try:
        if sys.platform == "win32":
            cmd = (
                "Get-CimInstance Win32_Process -Filter \"name='cloudflared.exe'\" | "
                f"Where-Object {{ $_.CommandLine -like '*{TUNNEL}*' }} | "
                "Select-Object -ExpandProperty ProcessId"
            )
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            ).stdout
        else:
            out = subprocess.run(
                ["pgrep", "-f", f"cloudflared.*{TUNNEL}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            ).stdout
        pids += [int(x) for x in out.split() if x.strip().isdigit()]
        scanned = True
    except Exception:  # noqa: BLE001 - best effort
        pass
    if not scanned:
        pid = _read_pid(PID_FILE)
        if pid is not None and _pid_alive(pid):
            pids.append(pid)
    return sorted(set(pids))


def _kill(pid: int) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
        else:
            os.kill(pid, 9)
    except Exception:  # noqa: BLE001
        pass


def _stop_tunnel_processes() -> None:
    for pid in _tunnel_pids():
        _kill(pid)
        print(f"[cloudflared-tunnel] killed stale tunnel pid={pid}", flush=True)
    _clear_pid(PID_FILE)


def _start_tunnel_process(cloudflared: str) -> int | None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(LOG_FILE, "ab") as logf:
            proc = subprocess.Popen(
                [cloudflared, "tunnel", "--config", CONFIG, "run", TUNNEL],
                stdout=logf,
                stderr=subprocess.STDOUT,
                **_popen_kwargs(),
            )
    except Exception as e:  # noqa: BLE001
        print(
            f"[cloudflared-tunnel] FAILED to start '{TUNNEL}': {e}",
            file=sys.stderr,
            flush=True,
        )
        return None

    time.sleep(max(0.0, STARTUP_GRACE_SEC))
    code = proc.poll()
    if code is not None:
        tail = _log_tail(LOG_FILE)
        extra = f": {tail}" if tail else ""
        print(
            f"[cloudflared-tunnel] FAILED — process exited {code} within "
            f"{STARTUP_GRACE_SEC}s (tunnel='{TUNNEL}'){extra}",
            file=sys.stderr,
            flush=True,
        )
        _clear_pid(PID_FILE)
        return None

    _write_pid(PID_FILE, proc.pid)
    return proc.pid


def _ensure_tunnel() -> None:
    """Start the tunnel, or repair it when the process is up but disconnected."""
    cloudflared = _cloudflared_bin()
    if not cloudflared:
        print(
            "[cloudflared-tunnel] cloudflared not found (set CLOUDFLARED_BIN), "
            "tunnel not started",
            file=sys.stderr,
            flush=True,
        )
        return
    if not os.path.isfile(CONFIG):
        print(
            f"[cloudflared-tunnel] config not found at {CONFIG}, tunnel not started",
            file=sys.stderr,
            flush=True,
        )
        return

    healthy, detail = _tunnel_health(cloudflared)
    pids = _tunnel_pids()
    if healthy and pids:
        print(
            f"[cloudflared-tunnel] tunnel '{TUNNEL}' healthy ({detail}, "
            f"local pid={pids[0]}), skip start",
            flush=True,
        )
        return
    if healthy and not pids:
        # The edge can keep listing a connector for a while after the local
        # process died; that stale row still routes traffic into the void.
        detail = "edge lists a connector but no local process is alive"

    print(
        f"[cloudflared-tunnel] tunnel '{TUNNEL}' unhealthy ({detail}) — restarting",
        flush=True,
    )
    _stop_tunnel_processes()

    pid = _start_tunnel_process(cloudflared)
    if pid is None:
        return

    deadline = time.time() + max(0.0, CONNECT_WAIT_SEC)
    while time.time() < deadline:
        healthy, detail = _tunnel_health(cloudflared)
        if healthy and _pid_alive(pid):
            print(
                f"[cloudflared-tunnel] Started tunnel '{TUNNEL}' "
                f"(pid={pid}, {detail}, log={LOG_FILE})",
                flush=True,
            )
            return
        time.sleep(2)

    print(
        f"[cloudflared-tunnel] WARNING tunnel '{TUNNEL}' pid={pid} started but "
        f"no connector within {CONNECT_WAIT_SEC}s ({detail}); log tail: "
        f"{_log_tail(LOG_FILE)}",
        file=sys.stderr,
        flush=True,
    )


# ── adapter ─────────────────────────────────────────────────────────────────


def _ensure_adapter() -> None:
    adapter = JIRA_BOT_DIR / "webhook" / "bitbucket_adapter.py"
    if not adapter.is_file():
        print(
            f"[cloudflared-tunnel] adapter not found at {adapter}, not started",
            file=sys.stderr,
            flush=True,
        )
        return

    if _port_open(ADAPTER_PORT):
        print(
            f"[cloudflared-tunnel] bitbucket adapter listening on :{ADAPTER_PORT}, "
            "skip start",
            flush=True,
        )
        return

    missing = [
        k
        for k in (
            "BITBUCKET_WEBHOOK_SECRET",
            "PI_QQBOT_PROACTIVE_DIR",
        )
        if not os.environ.get(k)
    ]
    if missing:
        print(
            f"[cloudflared-tunnel] adapter secrets missing "
            f"({', '.join(missing)}), not started",
            file=sys.stderr,
            flush=True,
        )
        return

    # pid file says alive but the port is dead → hung process, replace it
    stale = _read_pid(ADAPTER_PID_FILE)
    if stale is not None and _pid_alive(stale):
        print(
            f"[cloudflared-tunnel] adapter pid={stale} alive but :{ADAPTER_PORT} "
            "closed — restarting",
            flush=True,
        )
        _kill(stale)
        time.sleep(1)
    _clear_pid(ADAPTER_PID_FILE)

    # Use the current Python interpreter
    py = sys.executable or shutil.which("python") or "python"
    ADAPTER_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    try:
        with open(ADAPTER_LOG_FILE, "ab") as logf:
            proc = subprocess.Popen(
                [
                    py,
                    "-u",
                    str(adapter),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(ADAPTER_PORT),
                ],
                stdout=logf,
                stderr=subprocess.STDOUT,
                cwd=str(JIRA_BOT_DIR),
                env=env,
                **_popen_kwargs(),
            )
    except Exception as e:  # noqa: BLE001
        print(
            f"[cloudflared-tunnel] FAILED to start adapter: {e}",
            file=sys.stderr,
            flush=True,
        )
        return

    time.sleep(max(0.0, STARTUP_GRACE_SEC))
    code = proc.poll()
    if code is not None:
        tail = _log_tail(ADAPTER_LOG_FILE)
        extra = f": {tail}" if tail else ""
        print(
            f"[cloudflared-tunnel] FAILED — adapter exited {code} within "
            f"{STARTUP_GRACE_SEC}s{extra}",
            file=sys.stderr,
            flush=True,
        )
        _clear_pid(ADAPTER_PID_FILE)
        return

    _write_pid(ADAPTER_PID_FILE, proc.pid)
    print(
        f"[cloudflared-tunnel] Started bitbucket adapter "
        f"(pid={proc.pid}, log={ADAPTER_LOG_FILE}) on :{ADAPTER_PORT}",
        flush=True,
    )


# ── watchdog ────────────────────────────────────────────────────────────────


def _watchdog_loop(interval: float) -> None:
    while True:
        time.sleep(interval)
        try:
            _load_dotenv()
            _ensure_tunnel()
            _ensure_adapter()
        except Exception as e:  # noqa: BLE001 - never let the watchdog die
            print(
                f"[cloudflared-tunnel] watchdog error: {e}",
                file=sys.stderr,
                flush=True,
            )


def _start_watchdog() -> None:
    global _WATCHDOG_STARTED
    if WATCHDOG_INTERVAL_SEC <= 0:
        return
    with _WATCHDOG_LOCK:
        if _WATCHDOG_STARTED:
            return
        _WATCHDOG_STARTED = True
    t = threading.Thread(
        target=_watchdog_loop,
        args=(WATCHDOG_INTERVAL_SEC,),
        daemon=True,
        name="cloudflared-watchdog",
    )
    t.start()
    print(
        f"[cloudflared-tunnel] watchdog started (every {WATCHDOG_INTERVAL_SEC:.0f}s)",
        flush=True,
    )


async def handle(event_type, context):
    """Keep tunnel + adapter alive when the gateway starts (idempotent)."""
    _load_dotenv()
    _ensure_tunnel()
    _ensure_adapter()
    _start_watchdog()


if __name__ == "__main__":
    _load_dotenv()
    _ensure_tunnel()
    _ensure_adapter()
    _start_watchdog()
    print("[cloudflared-tunnel] service running; Ctrl+C to stop", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
