#!/usr/bin/env python3
"""Resolve Jira project.key + fixVersion (+ optional summary override) → git/PR target.

See config/repos.template.json and vault note「Jira Bot 项目状态」for rules.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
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


_NUMERIC_VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")


@dataclass
class VersionNorm:
    """Jira display name → extracted digits → padded x.y.z for matching."""

    raw: Optional[str]
    extracted: Optional[str]  # e.g. 12.0 (as found in the string)
    canonical: Optional[str]  # e.g. 12.0.0 (padded; used for versions / version_lines)


@dataclass
class ReviewConfig:
    """Review Gate prefs from repos.json (project + override merge).

    Missing / empty review block → enabled=False (gate off).
    """

    enabled: bool = False
    agent: str = "claude"
    model: Optional[str] = None  # alias or full id; resolved by orchestrator
    timeout_minutes: int = 20
    on_infra_fail: str = "reject"  # reject | skip


def merge_review_config(
    project: dict, override: Optional[dict] = None
) -> ReviewConfig:
    """Shallow-merge project.review ← override.review. Absent → disabled."""
    raw: dict[str, Any] = {}
    if isinstance(project.get("review"), dict):
        raw.update(project["review"])
    if override and isinstance(override.get("review"), dict):
        raw.update(override["review"])
    if not raw:
        return ReviewConfig()

    on_infra = str(raw.get("on_infra_fail") or "reject").strip().lower()
    if on_infra not in ("reject", "skip"):
        on_infra = "reject"

    agent = str(raw.get("agent") or "claude").strip().lower()
    if agent not in ("claude", "cursor", "copilot"):
        agent = "claude"

    try:
        timeout = int(raw.get("timeout_minutes") or 20)
    except (TypeError, ValueError):
        timeout = 10
    if timeout < 1:
        timeout = 1

    model = raw.get("model")
    model_s = str(model).strip() if model else None

    return ReviewConfig(
        enabled=bool(raw.get("enabled", False)),
        agent=agent,
        model=model_s or None,
        timeout_minutes=timeout,
        on_infra_fail=on_infra,
    )


@dataclass
class ResolveResult:
    project_key: str
    product_id: str
    provider: str
    workspace: str
    repo: str
    path: str
    branch: str
    agent: str
    version: Optional[str]  # canonical padded x.y.z when extractable
    version_raw: Optional[str] = None
    version_extracted: Optional[str] = None
    lint: Optional[str] = None
    test: Optional[str] = None
    matched_via: str = ""
    # Per-agent model prefs from repos.json, e.g. {"claude": "sonnet", "cursor": "grok"}
    models: dict = field(default_factory=dict)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    # Relative package dir under path (git root), e.g. "packages/overlay". None = whole repo.
    monorepo_package: Optional[str] = None


@dataclass
class Candidate:
    """One plausible repo for a ticket, with the evidence that produced it.

    This is a *hint*, not a decision: callers (Pi) pick, ask the user, or
    reject. No thresholds live here on purpose.
    """

    repo: str
    score: int
    why: list = field(default_factory=list)
    path: Optional[str] = None
    branch: Optional[str] = None
    branch_options: list = field(default_factory=list)
    source: str = "scored"  # explicit | scored


@dataclass
class BranchOption:
    """A plausible base branch, with why it is plausible."""

    branch: str
    why: str
    confidence: str  # "high" -> usable as-is; "low" -> ask the user


# Publish-line names, most-specific first. Used only to rank remote probes.
PUBLISH_BRANCH_ORDER = ("qa", "staging", "Dev", "Staging", "dev", "main", "master")
# Branches that are work-in-progress, never a base for a fix branch.
BRANCH_NOISE = re.compile(
    r"^(?:HEAD|fix/|feat/|feature/|refactor/|chore/|hotfix/|merge$|.+-(?:ads|wip)$)",
    re.I,
)
BRANCH_ACTIVE_DAYS = 90


# Weights: ticket wording is stronger evidence than the release-version prior.
# CG-21351 proved the prior alone points at the wrong repo.
KEYWORD_POINTS = 25
KEYWORD_MAX_HITS = 3
COMPONENT_POINTS = 30
VERSION_POINTS = 10


def normalize_monorepo_package(raw: Optional[str]) -> Optional[str]:
    """Normalize relative package path; reject absolute / parent traversal."""
    if raw is None:
        return None
    s = str(raw).strip().replace("\\", "/")
    if not s:
        return None
    if Path(s).is_absolute() or s.startswith("/"):
        raise ValueError(f"monorepo_package must be relative to repo path: {raw!r}")
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"invalid monorepo_package: {raw!r}")
    return "/".join(parts)


def strip_leading_v(version: str) -> str:
    v = (version or "").strip()
    if len(v) >= 2 and v[0] in "vV" and v[1].isdigit():
        return v[1:]
    return v


def extract_numeric_version(raw: Optional[str]) -> Optional[str]:
    """Pull the first x.y or x.y.z from a marketing / irregular version string."""
    if not raw or not str(raw).strip():
        return None
    m = _NUMERIC_VERSION_RE.search(str(raw).strip())
    return m.group(1) if m else None


def pad_semver(version: str) -> str:
    """Pad to x.y.z (e.g. 12.0 → 12.0.0). Truncates to 3 components."""
    parts = [p for p in str(version).strip().split(".") if p != ""]
    if not parts:
        return str(version).strip()
    while len(parts) < 3:
        parts.append("0")
    return ".".join(parts[:3])


def normalize_version(raw: Optional[str]) -> VersionNorm:
    if raw is None or not str(raw).strip():
        return VersionNorm(None, None, None)
    text = str(raw).strip()
    extracted = extract_numeric_version(text)
    if not extracted:
        return VersionNorm(text, None, None)
    return VersionNorm(text, extracted, pad_semver(extracted))


def _match_key(version_name: str) -> str:
    """Canonical key for equality: padded semver if numeric, else strip-v lower."""
    ext = extract_numeric_version(version_name)
    if ext:
        return pad_semver(ext)
    return strip_leading_v(version_name).lower()


def find_versions_entry(versions: dict, version_name: str) -> Optional[dict]:
    if not version_name or not versions:
        return None
    target = _match_key(version_name)
    for k, v in versions.items():
        if _match_key(str(k)) == target:
            return v
    return None


def find_version_line(version_lines: dict, version_name: str) -> Optional[dict]:
    if not version_name or not version_lines:
        return None
    candidates: list[str] = []
    ext = extract_numeric_version(version_name)
    if ext:
        candidates.append(pad_semver(ext).lower())
        candidates.append(ext.lower())
    candidates.append(strip_leading_v(version_name).lower())

    best_cfg = None
    best_len = -1
    for cand in candidates:
        for prefix, cfg in version_lines.items():
            pl = str(prefix).lower()
            if cand.startswith(pl) and len(pl) > best_len:
                best_cfg = cfg
                best_len = len(pl)
    return best_cfg


def version_for_branch_pattern(version_for_branch: str) -> str:
    """Form used in branch_pattern {version}: always major.minor (ignore patch).

    11.11.0 / 11.11.2 / 11.11 → 11.11 → dev/11.11.x
    11.12 → 11.12 → dev/11.12.x
    """
    ver = version_for_branch.strip()
    ext = extract_numeric_version(ver)
    if not ext:
        return strip_leading_v(ver)
    parts = ext.split(".")
    if len(parts) >= 2:
        return f"{parts[0]}.{parts[1]}"
    return ext


def apply_branch_pattern(pattern: str, version_for_branch: str) -> str:
    """Substitute {version}. Matching may use padded x.y.z; branches always major.minor."""
    return pattern.replace("{version}", version_for_branch_pattern(version_for_branch))


def _merge(base: dict, overlay: dict) -> dict:
    out = dict(base or {})
    for k, v in (overlay or {}).items():
        if v is not None:
            out[k] = v
    return out


def _pick_override(project: dict, summary: str, force_product: Optional[str]) -> Optional[dict]:
    overrides = project.get("overrides") or []
    if force_product:
        want = force_product.strip().lower()
        for o in overrides:
            oid = o.get("id")
            if oid is not None and str(oid).lower() == want:
                return o
        raise ValueError(f"unknown product override id: {force_product}")
    text = summary or ""
    for o in overrides:
        pat = (o.get("match") or {}).get("summary")
        if not pat:
            continue
        if re.search(pat, text):
            return o
    return None


def _resolve_branch_and_repo(
    scope: dict,
    project: dict,
    version_name: Optional[str],
    locked: Optional[dict] = None,
) -> tuple[dict, str]:
    """Return (repo fields dict, matched_via).

    locked: if set (from override), repo/path come from locked; branch still resolved.
    scope: override or project dict that may contain versions/version_lines/branch_pattern/default.

    Matching uses padded canonical (12.0.0). branch_pattern uses extracted (12.0).
    """
    project_defaults = {
        "provider": project.get("provider", "bitbucket"),
        "workspace": project.get("workspace"),
        "agent": project.get("agent", "claude"),
        "lint": project.get("lint"),
        "test": project.get("test"),
        "models": dict(project.get("models") or {}),
    }
    default = scope.get("default") or project.get("default") or {}
    branch_pattern = (
        scope.get("branch_pattern")
        or project.get("branch_pattern")
        or "dev/{version}.x"
    )

    base = _merge(project_defaults, default)
    if locked:
        base = _merge(
            base,
            {
                k: locked[k]
                for k in ("repo", "path", "workspace", "provider", "agent", "lint", "test")
                if k in locked and locked[k] is not None
            },
        )
        # Deep-merge models so override can override one agent without dropping others
        if isinstance(locked.get("models"), dict):
            merged_models = dict(base.get("models") or {})
            merged_models.update(
                {str(k): str(v) for k, v in locked["models"].items() if v}
            )
            base["models"] = merged_models
        # Package focus is product-specific: only take from override, never inherit
        # project.default.monorepo_package (e.g. desktop) onto overlay.
        if "monorepo_package" in locked:
            base["monorepo_package"] = locked.get("monorepo_package")
        else:
            base.pop("monorepo_package", None)

    versions = scope.get("versions") or {}
    version_lines = scope.get("version_lines") or {}

    if not version_name:
        return base, "default(no-version)"

    norm = normalize_version(version_name)
    # Equality / prefix match on padded form when possible; else raw strip-v
    match_ver = norm.canonical or strip_leading_v(version_name)
    # Keep branch names like dev/12.0.x (not dev/12.0.0.x)
    branch_ver = norm.extracted or match_ver

    entry = find_versions_entry(versions, match_ver)
    if entry:
        merged = _merge(base, entry)
        if locked:
            for k in ("repo", "path"):
                if k in locked and locked[k]:
                    merged[k] = locked[k]
        return merged, "versions"

    # Prefer scope version_lines; if locked override has none, do NOT use project
    # version_lines for repo/path (those point at Cortex PC repos). Only use
    # branch_pattern for branch when locked.
    if locked:
        line = find_version_line(version_lines, match_ver) if version_lines else None
        if line:
            merged = _merge(base, line)
            for k in ("repo", "path"):
                if k in locked and locked[k]:
                    merged[k] = locked[k]
            if "branch" not in line:
                merged["branch"] = apply_branch_pattern(branch_pattern, branch_ver)
            return merged, "override.version_lines+pattern"
        merged = dict(base)
        merged["branch"] = apply_branch_pattern(branch_pattern, branch_ver)
        return merged, "override+branch_pattern"

    line = find_version_line(version_lines or project.get("version_lines") or {}, match_ver)
    if line:
        merged = _merge(base, line)
        if "branch" not in line:
            merged["branch"] = apply_branch_pattern(branch_pattern, branch_ver)
        return merged, "version_lines+pattern"

    merged = dict(base)
    merged["branch"] = apply_branch_pattern(branch_pattern, branch_ver)
    return merged, "default+branch_pattern"


def resolve(
    repos_config: dict,
    project_key: str,
    *,
    summary: str = "",
    version_name: Optional[str] = None,
    force_product: Optional[str] = None,
) -> ResolveResult:
    project = repos_config.get(project_key)
    if not project:
        raise ValueError(f"project key {project_key!r} not found in repos.json")

    norm = normalize_version(version_name)

    override = _pick_override(project, summary, force_product)
    if override:
        fields, via = _resolve_branch_and_repo(
            override, project, version_name, locked=override
        )
        product_id = override.get("id") or "override"
        matched_via = f"override:{product_id}/{via}"
    else:
        fields, via = _resolve_branch_and_repo(project, project, version_name)
        product_id = "default"
        matched_via = via

    required = ("provider", "workspace", "repo", "path", "branch")
    missing = [k for k in required if not fields.get(k)]
    if missing:
        raise ValueError(f"incomplete resolve for {project_key}: missing {missing} ({matched_via})")

    models = fields.get("models") or {}
    if not isinstance(models, dict):
        models = {}
    # Project-level models as base; override/locked models already merged into fields
    if not models and isinstance(project.get("models"), dict):
        models = dict(project["models"])

    review = merge_review_config(project, override)

    try:
        monorepo_package = normalize_monorepo_package(fields.get("monorepo_package"))
    except ValueError as e:
        raise ValueError(f"incomplete resolve for {project_key}: {e}") from e

    return ResolveResult(
        project_key=project_key,
        product_id=product_id,
        provider=fields["provider"],
        workspace=fields["workspace"],
        repo=fields["repo"],
        path=fields["path"],
        branch=fields["branch"],
        agent=fields.get("agent") or "claude",
        version=norm.canonical or version_name,
        version_raw=norm.raw,
        version_extracted=norm.extracted,
        lint=fields.get("lint"),
        test=fields.get("test"),
        matched_via=matched_via,
        models={str(k): str(v) for k, v in models.items() if v},
        review=review,
        monorepo_package=monorepo_package,
    )


# ── candidates (evidence only; the caller decides) ─────────────────────────


def load_scope(path: Optional[Path] = None) -> dict:
    """Load config/repo-scope.json. Missing/invalid -> {} (routing still works)."""
    p = Path(path) if path else Path(__file__).resolve().parents[3] / "config" / "repo-scope.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, dict)}


def _repo_registry(project: dict) -> dict:
    """repos.json optional `repos` block: repo name -> {path, branch}."""
    reg = project.get("repos")
    if not isinstance(reg, dict):
        return {}
    return {str(k): v for k, v in reg.items() if isinstance(v, dict)}


def _remote_branches(repo_path: Path) -> list:
    """[(branch, age_days)] for origin refs, newest first. [] on any failure."""
    try:
        r = subprocess.run(
            [
                "git", "for-each-ref", "--sort=-committerdate",
                "--format=%(committerdate:short)|%(refname:short)",
                "refs/remotes/origin",
            ],
            cwd=repo_path, capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    today = date.today()
    out = []
    for line in (r.stdout or "").splitlines():
        raw, _, ref = line.partition("|")
        ref = ref.strip()
        if not ref.startswith("origin/"):
            continue
        branch = ref[len("origin/"):]
        if not branch or BRANCH_NOISE.match(branch):
            continue
        try:
            d = datetime.strptime(raw.strip()[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        out.append((branch, (today - d).days))
    return out


def branch_options(
    repo_path: Optional[Path],
    *,
    registry_branch: Optional[str] = None,
    version_branch: Optional[str] = None,
) -> list:
    """Ranked base-branch guesses for one repo.

    Order: fixVersion-derived > repos.json registry > remote activity probe.
    The probe only ranks; anything ambiguous is confidence="low" so the caller
    asks the user rather than guessing (a wrong base branch opens a silent,
    wrong PR).
    """
    opts: list = []
    seen: set = set()

    def add(branch, why, conf):
        if branch and str(branch) not in seen:
            seen.add(str(branch))
            opts.append(BranchOption(str(branch), why, conf))

    add(version_branch, "fixVersion → 版本线", "high")
    add(registry_branch, "repos.json repos[branch] 配置", "high")

    if repo_path and repo_path.is_dir():
        probed = _remote_branches(repo_path)
        active = [(b, age) for b, age in probed if age <= BRANCH_ACTIVE_DAYS]

        def rank(item):
            b, age = item
            try:
                idx = PUBLISH_BRANCH_ORDER.index(b)
            except ValueError:
                idx = len(PUBLISH_BRANCH_ORDER)
            return (idx, age)

        active.sort(key=rank)
        if len(active) == 1:
            b, age = active[0]
            add(b, f"远端唯一活跃发布分支（{age} 天前）", "high")
        elif active:
            for b, age in active[:3]:
                add(b, f"远端活跃（{age} 天前），存在多个候选", "low")
        elif probed:
            b, age = probed[0]
            add(b, f"远端最活跃但已 {age} 天无提交", "low")

    return opts


def _version_repo(project: dict, version_name: Optional[str]) -> Optional[tuple]:
    """(repo, path, branch, label) from versions / version_lines + branch_pattern."""
    if not version_name:
        return None
    norm = normalize_version(version_name)
    match_ver = norm.canonical or strip_leading_v(version_name)
    if not match_ver:
        return None
    entry = find_versions_entry(project.get("versions") or {}, match_ver)
    label = "versions"
    if not entry:
        entry = find_version_line(project.get("version_lines") or {}, match_ver)
        label = "version_lines"
    if not entry:
        return None
    repo = entry.get("repo")
    if not repo:
        return None
    branch = entry.get("branch") or apply_branch_pattern(
        project.get("branch_pattern") or "dev/{version}.x",
        norm.extracted or match_ver,
    )
    return str(repo), entry.get("path"), branch, f"{label}: {version_name}"


def candidates(
    repos_config: dict,
    project_key: str,
    *,
    summary: str = "",
    description: str = "",
    component: str = "",
    version_name: Optional[str] = None,
    force_product: Optional[str] = None,
    scope: Optional[dict] = None,
    workspace_root: Optional[str] = None,
) -> list:
    """Rank plausible repos for a ticket. Pure: same input -> same output.

    Explicit override wins outright (single candidate, source="explicit").
    Otherwise accumulate evidence:
      - scope keywords found in summary+description  (+25 each, max 3)
      - Jira component matches a repo name/keyword    (+30)
      - fixVersion -> version_lines                   (+10, weak prior)

    No thresholds, no tie-breaking beyond score/repo, no ledger access.
    """
    project = repos_config.get(project_key)
    if not project:
        raise ValueError(f"project key {project_key!r} not found in repos.json")

    scope_cfg = load_scope() if scope is None else scope
    text = f"{summary}\n{description}".lower()
    comp = (component or "").strip().lower()

    # 1) explicit override -> authoritative single candidate
    if force_product or summary:
        try:
            override = _pick_override(project, summary, force_product)
        except ValueError:
            raise
        if override:
            full = resolve(
                repos_config,
                project_key,
                summary=summary,
                version_name=version_name,
                force_product=force_product,
            )
            return [
                Candidate(
                    repo=full.repo,
                    score=100,
                    why=[f"explicit override: {full.product_id}"],
                    path=full.path,
                    branch=full.branch,
                    branch_options=(
                        [{"branch": full.branch, "why": "explicit override", "confidence": "high"}]
                        if full.branch else []
                    ),
                    source="explicit",
                )
            ]

    acc: dict = {}

    def add(repo: str, pts: int, why: str) -> None:
        rec = acc.setdefault(repo, {"score": 0, "why": []})
        rec["score"] += pts
        rec["why"].append(why)

    # 2) weak prior: release version
    vr = _version_repo(project, version_name)
    if vr:
        repo, path, branch, label = vr
        add(repo, VERSION_POINTS, f"{label} (weak prior)")
        acc[repo]["path"] = path
        acc[repo]["branch"] = branch

    # 3) Jira component
    if comp:
        for name, entry in scope_cfg.items():
            kws = [str(k).strip().lower() for k in (entry.get("keywords") or [])]
            if comp == name.lower() or comp in kws:
                add(name, COMPONENT_POINTS, f"component={component}")

    # 4) ticket wording vs scope keywords
    for name, entry in scope_cfg.items():
        hits = [str(k) for k in (entry.get("keywords") or []) if str(k).lower() in text]
        if hits:
            capped = hits[:KEYWORD_MAX_HITS]
            add(name, KEYWORD_POINTS * len(capped), "keyword: " + ", ".join(capped))

    registry = _repo_registry(project)
    out = []
    for name, rec in acc.items():
        reg = registry.get(name) or {}
        path = rec.get("path") or reg.get("path")
        if not path and workspace_root:
            guess = Path(workspace_root) / name
            if guess.is_dir():
                path = str(guess)
        opts = branch_options(
            Path(path) if path else None,
            registry_branch=reg.get("branch"),
            version_branch=rec.get("branch"),
        )
        out.append(
            Candidate(
                repo=name,
                score=rec["score"],
                why=rec["why"],
                path=path,
                branch=opts[0].branch if opts else None,
                branch_options=[asdict(o) for o in opts],
            )
        )
    out.sort(key=lambda c: (-c.score, c.repo))
    return out


def load_repos(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def project_key_from_issue(issue_key: str) -> str:
    return issue_key.split("-", 1)[0]


if __name__ == "__main__":
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="Resolve repos.json mapping")
    ap.add_argument("issue_key", help="e.g. CG-20914")
    ap.add_argument("--summary", default="")
    ap.add_argument("--version", default=None)
    ap.add_argument("--product", default=None, help="force override id, e.g. overlay")
    ap.add_argument("--candidates", action="store_true",
                    help="only rank plausible repos (evidence, no decision)")
    ap.add_argument("--description", default="", help="ticket description, used for keyword scoring")
    ap.add_argument("--component", default="", help="Jira component, strong signal")
    ap.add_argument("--workspace-root", default=None,
                    help="dir holding repo checkouts (used to guess paths for scope-only repos)")
    ap.add_argument("--scope-file", default=None,
                    help="path to repo-scope.json (default: config/repo-scope.json)")
    ap.add_argument(
        "--repos",
        default=None,
        help="path to repos.json (default: repo config/repos.json)",
    )
    args = ap.parse_args()

    root = Path(__file__).resolve().parents[3]
    repos_path = Path(args.repos) if args.repos else root / "config" / "repos.json"
    if not repos_path.is_file():
        print(json.dumps({"error": f"repos.json not found: {repos_path}"}), file=sys.stderr)
        sys.exit(1)

    cfg = load_repos(repos_path)
    pk = project_key_from_issue(args.issue_key)

    if args.candidates:
        try:
            cands = candidates(
                cfg,
                pk,
                summary=args.summary,
                description=args.description,
                component=args.component,
                version_name=args.version,
                force_product=args.product,
                scope=load_scope(Path(args.scope_file) if args.scope_file else None),
                workspace_root=args.workspace_root,
            )
        except Exception as e:  # noqa: BLE001 - CLI boundary
            print(json.dumps({"error": str(e)}, ensure_ascii=False))
            sys.exit(1)
        print(json.dumps(
            {"candidates": [asdict(c) for c in cands]},
            ensure_ascii=False, indent=2,
        ))
        sys.exit(0)

    try:
        r = resolve(
            cfg,
            pk,
            summary=args.summary,
            version_name=args.version,
            force_product=args.product,
        )
    except Exception as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        sys.exit(1)
    print(json.dumps(asdict(r), ensure_ascii=False, indent=2))
