#!/usr/bin/env python3
"""Install Pi Jira Bot: Magpie Library skills, local config, Windows tasks."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
DEFAULT_AGENTS = "pi,claude,copilot,cursor,grok"


def run(cmd: list[str], *, check: bool = True, quiet: bool = False) -> subprocess.CompletedProcess:
    if not quiet:
        print("$", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)
    return result


def bot_home() -> Path:
    raw = os.environ.get("PI_JIRA_BOT_HOME")
    return Path(raw) if raw else HOME / ".pi" / "jira-bot"


def install_skills(agents: str) -> None:
    if not shutil.which("magpie"):
        raise SystemExit("magpie CLI not found in PATH")
    stage_root = HOME / ".agents" / "skills"
    stage_root.mkdir(parents=True, exist_ok=True)
    listing = subprocess.run(["magpie", "library"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout or ""
    existing = set()
    in_skills = False
    for line in listing.splitlines():
        if line.strip() == "Skills":
            in_skills = True
            continue
        if in_skills:
            if line.startswith("  "):
                existing.add(line.strip().split()[0])
            elif line.strip():
                in_skills = False
    for skill in sorted((ROOT / "skills").iterdir()):
        if not (skill / "SKILL.md").is_file():
            continue
        name = skill.name
        stage = stage_root / name
        if stage.is_symlink() or stage.is_file():
            stage.unlink()
        elif stage.exists():
            shutil.rmtree(stage)
        shutil.copytree(skill, stage)
        if name in existing:
            run(["magpie", "library", "skill", "rm", name], check=False, quiet=True)
        r = run(["magpie", "library", "skill", "hand-over", name], check=False)
        if r.returncode != 0:
            print(f"  ! hand-over failed for {name}: {r.stderr.strip()}")
            continue
        run(["magpie", "library", "skill", "agents", name, agents], check=False)
        print(f"  [ok] {name} -> {agents}")
    run(["magpie", "library", "sync"], check=False)


def install_config() -> None:
    home = bot_home()
    cfg = home / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    for src_name, dst_name in (
        ("repos.template.json", "repos.json"),
        ("repo-scope.template.json", "repo-scope.json"),
    ):
        src = ROOT / "config" / src_name
        dst = cfg / dst_name
        if src.is_file() and not dst.exists():
            shutil.copy2(src, dst)
            print(f"  copied {dst}")
        elif dst.exists():
            print(f"  kept existing {dst}")
    env_template = HOME / ".pi" / "jira-bot" / ".env.template"
    if not env_template.exists():
        shutil.copy2(ROOT / "config" / "env.template", env_template)
        print(f"  copied {env_template}")


def install_tasks(digest_time: str) -> None:
    if sys.platform != "win32":
        print("  tasks: skipped (Windows only)")
        return
    script = ROOT / "windows" / "install-tasks.ps1"
    run([
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(script), "-DigestTime", digest_time,
    ])


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Install Pi Jira Bot for Pi + Magpie")
    ap.add_argument("--agents", default=DEFAULT_AGENTS, help="Magpie Library skill agents (comma separated)")
    ap.add_argument("--skip-skills", action="store_true")
    ap.add_argument("--skip-tasks", action="store_true")
    ap.add_argument("--digest-time", default="09:00", help="Weekday digest time (HH:mm)")
    args = ap.parse_args()

    if not args.skip_skills:
        print("== Installing skills into Magpie Library ==")
        install_skills(args.agents)
    print("== Preparing local config ==")
    install_config()
    if not args.skip_tasks:
        print("== Registering Windows scheduled tasks ==")
        install_tasks(args.digest_time)

    print(f"""
Done.

Next steps:
1. Copy {bot_home() / '.env.template'} to {bot_home() / '.env'} and fill credentials
   (never commit .env). Set PI_JIRA_BOT_HOME if you use another home directory.
2. Edit {bot_home() / 'config' / 'repos.json'} for your ticket -> repo mapping.
3. Configure patched pi-qqbot (~/.pi/qqbot/pi-qqbot.json) so proactive triggers reach QQ.
4. Verify: magpie library && python -m py_compile skills/jira-bug-digest/scripts/jira_report.py
""")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
