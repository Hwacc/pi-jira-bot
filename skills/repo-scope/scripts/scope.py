#!/usr/bin/env python3
"""Maintain config/repo-scope.json -- the repo -> responsibility map used by /fix routing.

See skills/repo-scope/SKILL.md for the workflow and the source-vs-artifact rules.

Commands:
  collect <repo-path>   Print drafting material for one repo (read-only).
  set <repo> <scope>    Create/update an entry, refresh `updated`.
  list                  One line per repo.
  check                 Schema + staleness + shared-keyword report.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional


def _configure_stdio() -> None:
    """Avoid UnicodeEncodeError on Windows GBK consoles / pipes."""
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
                continue
            except Exception:
                pass
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            try:
                import io

                setattr(
                    sys,
                    stream_name,
                    io.TextIOWrapper(buf, encoding="utf-8", errors="replace", line_buffering=True),
                )
            except Exception:
                pass


_configure_stdio()

ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = ROOT / "config"
SCOPE_PATH = CONFIG_DIR / "repo-scope.json"
TEMPLATE_PATH = CONFIG_DIR / "repo-scope.template.json"

STALE_DAYS = 180
SKIP_DIRS = {
    "node_modules", "vendor", ".git", "dist", "build", "out", "target",
    "coverage", "__pycache__", ".venv", "venv", ".next", ".nuxt", "runtime",
}
BUILD_HINTS = (
    "gulpfile", "webpack.config", "vite.config", "rsbuild.config",
    "rollup.config", "Makefile", "bitbucket-pipelines", ".github/workflows",
)


# ── storage ────────────────────────────────────────────────────────────────


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_template() -> dict:
    if not TEMPLATE_PATH.is_file():
        raise SystemExit(f"template missing: {TEMPLATE_PATH}")
    return _read_json(TEMPLATE_PATH)


def load_scope(*, create: bool = False) -> dict:
    """Load repo-scope.json; when create=True seed it from the template."""
    if SCOPE_PATH.is_file():
        return _read_json(SCOPE_PATH)
    if not create:
        return {}
    data = load_template()
    # Drop the template's own documentation keys and example entry.
    data = {k: v for k, v in data.items() if not k.startswith("_")}
    data.pop("example-repo", None)
    save_scope(data)
    return data


def save_scope(data: dict) -> None:
    SCOPE_PATH.parent.mkdir(parents=True, exist_ok=True)
    SCOPE_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def entries(scope: dict) -> dict[str, dict]:
    """Real repo entries only (template docs / examples excluded)."""
    return {
        k: v for k, v in scope.items()
        if not k.startswith("_") and isinstance(v, dict)
    }


# ── collect ────────────────────────────────────────────────────────────────


def _head_lines(path: Path, n: int = 30) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [ln.rstrip() for ln in text.splitlines()[:n] if ln.strip()]


def _manifest(repo: Path) -> Optional[dict]:
    for name in ("package.json", "composer.json"):
        f = repo / name
        if not f.is_file():
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        out: dict[str, Any] = {"file": name}
        for key in ("name", "description", "version", "main", "module"):
            val = d.get(key)
            if isinstance(val, str) and val.strip():
                out[key] = val.strip()
        scripts = d.get("scripts")
        if isinstance(scripts, dict) and scripts:
            # Keep the recipe text; it is how artifacts get detected.
            out["scripts"] = {
                str(k): str(v)[:160] for k, v in list(scripts.items())[:10]
            }
        return out
    return None


def _top_dirs(repo: Path) -> list[str]:
    try:
        items = sorted(repo.iterdir())
    except OSError:
        return []
    dirs = [
        p.name for p in items
        if p.is_dir() and p.name not in SKIP_DIRS and not p.name.startswith(".")
    ]
    return dirs[:25]


def _build_files(repo: Path) -> list[str]:
    found: list[str] = []
    try:
        for p in repo.iterdir():
            if p.is_file() and any(h in p.name for h in BUILD_HINTS):
                found.append(p.name)
    except OSError:
        pass
    return found


def _git(repo: Path) -> dict:
    def run(*args: str) -> str:
        try:
            r = subprocess.run(
                ["git", *args], cwd=repo, capture_output=True, text=True, timeout=20
            )
            return r.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    if not run("rev-parse", "--is-inside-work-tree"):
        return {}
    subjects = run("log", "-12", "--format=%s").splitlines()
    touched = run("log", "-10", "--name-only", "--format=").splitlines()
    counts: dict[str, int] = {}
    for line in touched:
        line = line.strip()
        if not line:
            continue
        top = line.split("/")[0] if "/" in line else line
        counts[top] = counts.get(top, 0) + 1
    hot = sorted(counts.items(), key=lambda kv: -kv[1])[:12]
    return {
        "recent_subjects": subjects,
        "hot_paths": [{"path": p, "commits": n} for p, n in hot],
        "branch": run("rev-parse", "--abbrev-ref", "HEAD"),
    }


def collect(repo: Path) -> dict:
    if not repo.is_dir():
        raise SystemExit(f"not a directory: {repo}")
    payload: dict[str, Any] = {"repo_path": str(repo)}

    for name in ("README.md", "readme.md", "README.rst", "README.txt"):
        f = repo / name
        if f.is_file():
            payload["readme_head"] = _head_lines(f)
            break

    manifest = _manifest(repo)
    if manifest:
        payload["manifest"] = manifest

    dirs = _top_dirs(repo)
    if dirs:
        payload["top_dirs"] = dirs

    builds = _build_files(repo)
    if builds:
        payload["build_files"] = builds

    git = _git(repo)
    if git:
        payload["git"] = git

    payload["_hint"] = (
        "Write scope from evidence (controllers, services, i18n keys, deploy config), "
        "not from the manifest description. If you see src->dist style build scripts or "
        "a generated header, say so inside scope."
    )
    return payload


# ── commands ───────────────────────────────────────────────────────────────


def cmd_collect(args: argparse.Namespace) -> int:
    print(json.dumps(collect(Path(args.repo_path)), ensure_ascii=False, indent=2))
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    repo = args.repo.strip()
    if not repo:
        print("error: repo name is required", file=sys.stderr)
        return 2
    scope_text = (args.scope or "").strip()
    if not scope_text:
        print("error: scope text is required", file=sys.stderr)
        return 2

    data = load_scope(create=True)
    entry = dict(data.get(repo) or {})
    entry["scope"] = scope_text
    entry["updated"] = date.today().isoformat()
    if args.keywords is not None:
        kws = [k.strip() for k in args.keywords.split(",") if k.strip()]
        entry["keywords"] = kws
    if args.tech:
        entry["tech"] = args.tech.strip()
    entry["auto"] = bool(args.auto)
    data[repo] = entry
    save_scope(data)
    print(f"ok: {repo} written to {SCOPE_PATH}")
    return 0


def cmd_list(_: argparse.Namespace) -> int:
    data = entries(load_scope())
    if not data:
        print(f"(empty) {SCOPE_PATH} does not exist yet")
        return 0
    for name in sorted(data):
        e = data[name]
        head = (e.get("scope") or "").replace("\n", " ")[:70]
        kws = ",".join(e.get("keywords") or [])
        flag = " [auto]" if e.get("auto") else ""
        print(f"{name:24s} {head}{flag}")
        if kws:
            print(f"{'':24s} keywords: {kws}")
    return 0


def _parse_date(value: Any) -> Optional[date]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def cmd_check(_: argparse.Namespace) -> int:
    if not SCOPE_PATH.is_file():
        print(f"FAIL: {SCOPE_PATH} missing (run `set` first)")
        return 1
    try:
        raw = load_scope()
    except ValueError as e:
        print(f"FAIL: invalid JSON in {SCOPE_PATH}: {e}")
        return 1

    data = entries(raw)
    errors: list[str] = []
    warns: list[str] = []
    today = date.today()

    for name, e in sorted(data.items()):
        if not isinstance(e.get("scope"), str) or not e["scope"].strip():
            errors.append(f"{name}: missing/empty 'scope'")
        kws = e.get("keywords")
        if kws is not None and not (isinstance(kws, list) and all(isinstance(k, str) for k in kws)):
            errors.append(f"{name}: 'keywords' must be a list of strings")
        parsed = _parse_date(e.get("updated"))
        if parsed is None:
            errors.append(f"{name}: missing/invalid 'updated' (expect YYYY-MM-DD)")
        elif (today - parsed).days > STALE_DAYS:
            warns.append(f"{name}: stale — updated {(today - parsed).days} days ago")
        if e.get("auto"):
            warns.append(f"{name}: auto-drafted, needs human review (clear `auto`)")

    # Shared keywords: the usual cause of "keeps asking me which repo".
    owners: dict[str, list[str]] = {}
    for name, e in data.items():
        for k in e.get("keywords") or []:
            owners.setdefault(str(k).strip().lower(), []).append(name)
    for kw, repos in sorted(owners.items()):
        if len(repos) > 1:
            warns.append(f"keyword {kw!r} shared by {', '.join(sorted(repos))} — make them disjoint")

    for w in warns:
        print(f"WARN {w}")
    for err in errors:
        print(f"ERROR {err}")
    print(f"\n{len(data)} entries, {len(errors)} errors, {len(warns)} warnings")
    return 1 if errors else 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Maintain config/repo-scope.json")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("collect", help="print drafting material for a repo")
    p.add_argument("repo_path")
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("set", help="create/update one entry")
    p.add_argument("repo")
    p.add_argument("scope")
    p.add_argument("--keywords", default=None, help="comma separated")
    p.add_argument("--tech", default=None)
    p.add_argument("--auto", action="store_true", help="mark as agent draft, needs review")
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("list", help="one line per repo")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("check", help="schema, staleness, shared keywords")
    p.set_defaults(func=cmd_check)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
