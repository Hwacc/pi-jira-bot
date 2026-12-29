#!/usr/bin/env python3
"""Jira PR lifecycle comments — called by Pi Jira Bot (not the Bitbucket adapter).

Usage:
  python pr_lifecycle.py fulfilled CG-20926 --pr-url URL [--branch fix/CG-20926] [--base main] \\
      [--repo razersw/x] [--actor Name] [--pr-id 19]
  python pr_lifecycle.py rejected CG-20926 --pr-url URL [--reason "..."] [--actor Name] ...

On fulfilled, also deletes the merged fix/<KEY> local branch, leftover worktree,
and remote branch. Rejected PRs are left untouched.

Env: JIRA_USER_EMAIL, JIRA_API_TOKEN, JIRA_CLOUD_ID (Pi Jira Bot .env)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional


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

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from jira_fix import (  # noqa: E402
    _bitbucket_http,
    find_repos_path,
    git,
    maybe_load_bot_env,
    post_jira_comment,
    run,
)
from repos_resolve import load_repos  # noqa: E402

def build_fulfilled_comment(args: argparse.Namespace) -> str:
    lines = [
        "✅ PR 已合入（Bitbucket → Pi）",
        f"PR: {args.pr_url or args.pr_id or '(unknown)'}",
    ]
    if args.branch or args.base:
        lines.append(f"分支: {args.branch or '?'} → {args.base or '?'}")
    if args.repo:
        lines.append(f"仓库: {args.repo}")
    if args.actor:
        lines.append(f"操作者: {args.actor}")
    lines.append("❤ Pi Jira Bot")
    return "\n".join(lines)


def build_rejected_comment(args: argparse.Namespace) -> str:
    lines = [
        "❌ PR 已被拒绝（Declined · Bitbucket → Pi）",
        f"PR: {args.pr_url or args.pr_id or '(unknown)'}",
    ]
    if args.branch or args.base:
        lines.append(f"分支: {args.branch or '?'} → {args.base or '?'}")
    if args.repo:
        lines.append(f"仓库: {args.repo}")
    if args.actor:
        lines.append(f"操作者: {args.actor}")
    reason = (args.reason or "").strip()
    if reason:
        lines.append(f"原因: {reason}")
    lines.append("❤ Pi Jira Bot")
    return "\n".join(lines)


def _norm(path: Path | str) -> str:
    return str(Path(path).resolve()).replace("\\", "/").lower()


def _same_commit(left: str, right: str) -> bool:
    a = (left or "").strip().lower()
    b = (right or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 12 and longer.startswith(shorter)


def _repo_entries(cfg: dict) -> list[tuple[str, str, str]]:
    """Return (workspace, repo slug, local path) entries from repos.json."""
    found: list[tuple[str, str, str]] = []

    def add(workspace: str, repo: object, path: object) -> None:
        name = str(repo or "").strip()
        loc = str(path or "").strip()
        if name and loc:
            found.append((workspace.strip(), name, loc))

    for project in cfg.values():
        if not isinstance(project, dict):
            continue
        default_ws = str(project.get("workspace") or "")
        repos = project.get("repos")
        if isinstance(repos, dict):
            for name, entry in repos.items():
                if isinstance(entry, dict):
                    add(
                        str(entry.get("workspace") or default_ws),
                        entry.get("repo") or name,
                        entry.get("path"),
                    )
                elif isinstance(entry, str):
                    add(default_ws, name, entry)
        default = project.get("default")
        if isinstance(default, dict):
            add(default_ws, default.get("repo"), default.get("path"))
        for section in ("versions", "version_lines"):
            node = project.get(section)
            if not isinstance(node, dict):
                continue
            for entry in node.values():
                if isinstance(entry, dict):
                    add(
                        str(entry.get("workspace") or default_ws),
                        entry.get("repo"),
                        entry.get("path"),
                    )
        for override in project.get("overrides") or []:
            if isinstance(override, dict):
                add(
                    str(override.get("workspace") or default_ws),
                    override.get("repo"),
                    override.get("path"),
                )
    return found


def local_repo_paths(repo_full_name: str, repos_path: Optional[Path] = None) -> list[Path]:
    raw = (repo_full_name or "").strip().strip("/")
    if "/" not in raw:
        return []
    workspace, slug = raw.split("/", 1)
    workspace = workspace.strip().lower()
    slug = slug.strip().lower()
    if not workspace or not slug:
        return []
    cfg = load_repos(repos_path or find_repos_path(None))
    paths: list[Path] = []
    seen: set[str] = set()
    for entry_ws, entry_repo, entry_path in _repo_entries(cfg):
        if entry_repo.strip().lower() != slug:
            continue
        if entry_ws and entry_ws.strip().lower() != workspace:
            continue
        path = Path(entry_path)
        key = _norm(path) if path.exists() else str(path).replace("\\", "/").lower()
        if key in seen:
            continue
        seen.add(key)
        paths.append(path)
    return paths


def _parse_worktrees(porcelain: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in porcelain.splitlines():
        if not line.strip():
            if current:
                items.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                items.append(current)
            current = {"path": line[len("worktree ") :]}
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :]
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :]
    if current:
        items.append(current)
    return items


def _branch_ref(branch: str) -> str:
    return f"refs/heads/{branch}"


def _rev_parse(repo: Path, ref: str) -> str:
    result = run(["git", "rev-parse", "--verify", ref], cwd=repo)
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip()


def _is_ancestor(repo: Path, maybe_ancestor: str, descendant: str) -> bool:
    result = run(
        ["git", "merge-base", "--is-ancestor", maybe_ancestor, descendant],
        cwd=repo,
    )
    return result.returncode == 0


def _remote_branch_sha(repo: Path, branch: str) -> str:
    result = run(["git", "ls-remote", "--heads", "origin", branch], cwd=repo, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"git ls-remote failed: {(result.stderr or result.stdout or '')[:300]}")
    line = (result.stdout or "").strip().splitlines()
    if not line:
        return ""
    return line[0].split()[0]


def _remove_registered_worktrees(repo: Path, branch: str) -> tuple[list[str], Optional[str]]:
    removed: list[str] = []
    listed = git(repo, "worktree", "list", "--porcelain", check=False)
    main = _norm(repo)
    for item in _parse_worktrees(listed):
        ref = item.get("branch") or ""
        if ref != _branch_ref(branch):
            continue
        wt = Path(item["path"])
        if _norm(wt) == main:
            return removed, f"main checkout is on {branch}; left local branch in place"
        result = run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo)
        if result.returncode != 0 and wt.exists():
            err = (result.stderr or result.stdout or "").strip()[:300]
            return removed, f"worktree remove failed for {wt}: {err}"
        shutil.rmtree(wt, ignore_errors=True)
        removed.append(str(wt))
    run(["git", "worktree", "prune"], cwd=repo)
    return removed, None


def _remove_orphan_temp_worktrees(repo: Path, key: str) -> list[str]:
    removed: list[str] = []
    needle = f"fix-{key.replace('/', '_')}"
    repo_mark = _norm(repo)
    temp = Path(tempfile.gettempdir())
    for root in temp.glob("jira-fix-wt-*"):
        candidate = root / needle
        if not candidate.is_dir():
            continue
        gitfile = candidate / ".git"
        owned = False
        if gitfile.is_file():
            text = gitfile.read_text(encoding="utf-8", errors="replace").replace("\\", "/").lower()
            owned = repo_mark in text
        elif not gitfile.exists():
            owned = True
        if not owned:
            continue
        shutil.rmtree(candidate, ignore_errors=True)
        if candidate.exists():
            continue
        removed.append(str(candidate))
        try:
            if root.exists() and not any(root.iterdir()):
                root.rmdir()
        except OSError:
            pass
    return removed


def _lookup_merged_commit(repo_full_name: str, pr_id: str) -> tuple[str, str]:
    """Return (commit, error). error is set when the PR is not merged or lookup failed."""
    raw = (repo_full_name or "").strip().strip("/")
    pr = (pr_id or "").strip()
    if "/" not in raw or not pr:
        return "", ""
    workspace, slug = raw.split("/", 1)
    url = (
        f"https://api.bitbucket.org/2.0/repositories/{workspace}/{slug}"
        f"/pullrequests/{pr}"
    )
    try:
        data = _bitbucket_http("GET", url, timeout=45)
    except Exception as exc:
        return "", f"PR lookup failed: {exc}"
    state = str(data.get("state") or "").upper()
    if state != "MERGED":
        return "", f"PR state is {state or 'unknown'}, not MERGED"
    commit = (
        ((data.get("source") or {}).get("commit") or {}).get("hash") or ""
    ).strip()
    return commit, ""


def cleanup_merged_fix(
    key: str,
    branch: str,
    repo_full_name: str,
    *,
    pr_id: str = "",
    source_commit: str = "",
    repo_path: str = "",
    repos_path: Optional[Path] = None,
) -> dict:
    expected_branch = f"fix/{key}"
    branch = (branch or "").strip()
    if not branch or branch.lower() != expected_branch.lower():
        return {
            "ok": False,
            "skipped": True,
            "reason": f"branch {branch or '(empty)'} is not {expected_branch}",
        }
    branch = expected_branch if branch.lower() == expected_branch.lower() else branch

    merged_commit = (source_commit or "").strip()
    lookup_note = ""
    if pr_id and repo_full_name:
        looked_up, lookup_error = _lookup_merged_commit(repo_full_name, pr_id)
        if lookup_error.startswith("PR state is"):
            return {"ok": False, "skipped": True, "reason": lookup_error}
        if looked_up:
            merged_commit = looked_up
        elif lookup_error:
            lookup_note = lookup_error

    if repo_path:
        paths = [Path(repo_path)]
    else:
        try:
            paths = local_repo_paths(repo_full_name, repos_path)
        except Exception as exc:
            return {"ok": False, "reason": f"repos.json lookup failed: {exc}"}
    if not paths:
        return {
            "ok": False,
            "skipped": True,
            "reason": f"no local path for {repo_full_name or '(missing repo)'}",
        }

    results = [
        _cleanup_one_repo(path, key, branch, merged_commit) for path in paths
    ]
    ok = all(item.get("ok") for item in results)
    out = {"ok": ok, "branch": branch, "repos": results}
    if lookup_note:
        out["note"] = lookup_note
    if merged_commit:
        out["source_commit"] = merged_commit
    return out


def _cleanup_one_repo(repo: Path, key: str, branch: str, merged_commit: str) -> dict:
    result: dict = {
        "ok": False,
        "path": str(repo),
        "worktrees_removed": [],
        "local_branch": "absent",
        "remote_branch": "absent",
    }
    if not repo.is_dir():
        result["error"] = f"repo path does not exist: {repo}"
        return result
    if not (repo / ".git").exists():
        result["error"] = f"not a git repo: {repo}"
        return result

    try:
        removed, block = _remove_registered_worktrees(repo, branch)
        result["worktrees_removed"].extend(removed)
        result["worktrees_removed"].extend(_remove_orphan_temp_worktrees(repo, key))
        if block:
            result["error"] = block
            result["local_branch"] = "kept"
            return result

        fetch = run(["git", "fetch", "origin", "--prune"], cwd=repo, timeout=120)
        if fetch.returncode != 0:
            result["fetch_warning"] = (fetch.stderr or fetch.stdout or "").strip()[:300]

        remote_sha = _remote_branch_sha(repo, branch)
        local_sha = _rev_parse(repo, _branch_ref(branch))
        expected = merged_commit or remote_sha
        if expected and not _rev_parse(repo, expected):
            run(["git", "fetch", "origin", expected], cwd=repo, timeout=120)

        if remote_sha and merged_commit and not _same_commit(remote_sha, merged_commit):
            result["remote_branch"] = "kept"
            result["error"] = (
                f"remote {branch} is {remote_sha[:12]}, not merged commit {merged_commit[:12]}"
            )
            if local_sha:
                result["local_branch"] = "kept"
            return result

        if local_sha:
            safe = False
            if expected and (_same_commit(local_sha, expected) or _is_ancestor(repo, local_sha, expected)):
                safe = True
            elif remote_sha and (
                _same_commit(local_sha, remote_sha) or _is_ancestor(repo, local_sha, remote_sha)
            ):
                safe = True
            if not safe:
                result["local_branch"] = "kept"
                result["error"] = (
                    f"local {branch} has commits not in the merged tip; left in place"
                )
            else:
                deleted = run(["git", "branch", "-D", branch], cwd=repo)
                if deleted.returncode != 0:
                    result["local_branch"] = "kept"
                    result["error"] = (deleted.stderr or deleted.stdout or "").strip()[:300]
                    return result
                result["local_branch"] = "deleted"

        if remote_sha:
            pushed = run(
                ["git", "push", "origin", "--delete", branch],
                cwd=repo,
                timeout=120,
            )
            if pushed.returncode != 0:
                err = (pushed.stderr or pushed.stdout or "").strip()
                if "remote ref does not exist" in err.lower() or "unable to delete" in err.lower():
                    result["remote_branch"] = "absent"
                else:
                    result["remote_branch"] = "kept"
                    result["error"] = err[:300]
                    return result
            else:
                result["remote_branch"] = "deleted"
            run(["git", "fetch", "origin", "--prune"], cwd=repo, timeout=120)

        result["ok"] = result.get("local_branch") != "kept" and result.get("remote_branch") != "kept"
        if result["ok"]:
            result.pop("error", None)
        return result
    except Exception as exc:
        result["error"] = str(exc)[:400]
        return result


def format_cleanup_qq(cleanup: dict) -> str:
    if cleanup.get("skipped"):
        return f"⚠️ 未清理分支: {cleanup.get('reason') or 'skipped'}"
    if cleanup.get("ok"):
        branch = cleanup.get("branch") or "fix/<KEY>"
        return f"已清理 {branch}：本地分支、残留 worktree、远端分支"
    reasons = []
    if cleanup.get("reason"):
        reasons.append(str(cleanup["reason"]))
    for item in cleanup.get("repos") or []:
        if item.get("error"):
            reasons.append(str(item["error"]))
    detail = "; ".join(reasons) or "unknown error"
    return f"⚠️ 合入后清理未完成: {detail}"


def build_fulfilled_qq(args: argparse.Namespace, key: str, cleanup: Optional[dict]) -> str:
    lines = [
        f"✅ {key} 已合入",
        f"PR: {args.pr_url or args.pr_id or '(unknown)'}",
    ]
    if args.branch or args.base or args.repo:
        lines.append(
            f"{args.branch or '?'} → {args.base or '?'} · {args.repo or '?'}"
        )
    if cleanup is not None:
        lines.append(format_cleanup_qq(cleanup))
    return "\n".join(lines)


def main() -> int:
    maybe_load_bot_env()
    ap = argparse.ArgumentParser(description="Post Jira comment for PR lifecycle events")
    ap.add_argument("event", choices=["fulfilled", "rejected"], help="lifecycle event")
    ap.add_argument("issue_key", help="e.g. CG-20926")
    ap.add_argument("--pr-url", default="")
    ap.add_argument("--pr-id", default="")
    ap.add_argument("--branch", default="")
    ap.add_argument("--base", default="")
    ap.add_argument("--repo", default="")
    ap.add_argument("--actor", default="")
    ap.add_argument("--reason", default="", help="decline reason (rejected only)")
    ap.add_argument("--source-commit", default="", help="merged source commit (fulfilled)")
    ap.add_argument("--repo-path", default="", help="local git repo path override")
    ap.add_argument("--repos", default="", help="path to repos.json")
    ap.add_argument("--skip-cleanup", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    key = args.issue_key.upper().strip()
    if args.event == "fulfilled":
        text = build_fulfilled_comment(args)
    elif args.event == "rejected":
        text = build_rejected_comment(args)
    else:
        print(json.dumps({"ok": False, "error": f"unsupported event {args.event}"}))
        return 1

    if args.dry_run:
        payload = {"ok": True, "dry_run": True, "key": key, "comment": text}
        if args.event == "fulfilled":
            payload["message_qq"] = build_fulfilled_qq(args, key, None)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    comment_error = ""
    try:
        post_jira_comment(key, text)
    except Exception as exc:
        comment_error = str(exc)

    cleanup = None
    if args.event == "fulfilled" and not args.skip_cleanup:
        cleanup = cleanup_merged_fix(
            key,
            args.branch,
            args.repo,
            pr_id=args.pr_id,
            source_commit=args.source_commit,
            repo_path=args.repo_path,
            repos_path=Path(args.repos) if args.repos else None,
        )

    payload = {
        "ok": not comment_error,
        "key": key,
        "comment": text,
    }
    if comment_error:
        payload["error"] = comment_error
    if cleanup is not None:
        payload["cleanup"] = cleanup
        payload["message_qq"] = build_fulfilled_qq(args, key, cleanup)
        if not cleanup.get("ok"):
            payload["cleanup_ok"] = False
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 1 if comment_error else 0


if __name__ == "__main__":
    sys.exit(main())
