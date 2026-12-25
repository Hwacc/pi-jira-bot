#!/usr/bin/env python3
"""Fetch Jira bug details via Basic Auth. Portable — no hardcoded paths.

Requires env vars:
  JIRA_API_TOKEN     — Atlassian API token (from https://id.atlassian.com/manage-profile/security/api-tokens)
  JIRA_USER_EMAIL    — Atlassian account email
  JIRA_CLOUD_ID      — Jira cloud instance ID (find at https://<site>.atlassian.net/secure/admin/cloudid)
"""
import json, os, re, sys, base64, urllib.request, urllib.error
from pathlib import Path


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_configure_stdio()



def _load_bot_env() -> None:
    home = os.environ.get("PI_JIRA_BOT_HOME") or (str(Path.home() / ".pi" / "jira-bot"))
    env_file = Path(home) / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


_load_bot_env()

CLOUD_ID = os.environ.get("JIRA_CLOUD_ID", "")

def get_auth_header():
    email = os.environ.get("JIRA_USER_EMAIL", "")
    token = os.environ.get("JIRA_API_TOKEN", "")
    if not email or not token:
        raise RuntimeError("JIRA_USER_EMAIL or JIRA_API_TOKEN not set. See README for setup.")
    if not CLOUD_ID:
        raise RuntimeError("JIRA_CLOUD_ID not set. See README for setup.")
    creds = base64.b64encode(f"{email}:{token}".encode()).decode()
    return f"Basic {creds}"

def get_issue(auth, key):
    url = f"https://api.atlassian.com/ex/jira/{CLOUD_ID}/rest/api/3/issue/{key}?fields=summary,description,priority,status,created,reporter,comment,issuetype,project,attachment"
    req = urllib.request.Request(url, headers={"Authorization": auth, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} fetching {key}: {e.read().decode()[:300]}")
    f = data["fields"]

    desc = ""
    if f.get("description"):
        for c in f["description"].get("content", []):
            for p in c.get("content", []):
                if p.get("text"):
                    desc += p["text"] + "\n"

    comments = []
    for c in f.get("comment", {}).get("comments", [])[-5:]:
        body = ""
        for cb in c.get("body", {}).get("content", []):
            for cp in cb.get("content", []):
                if cp.get("text"):
                    body += cp["text"] + " "
        comments.append({
            "author": c.get("author", {}).get("displayName", "?"),
            "body": body.strip(),
            "created": c.get("created", "")[:10]
        })

    return {
        "key": data["key"],
        "summary": f["summary"],
        "description": desc.strip()[:500],
        "priority": f.get("priority", {}).get("name", "N/A"),
        "status": f.get("status", {}).get("name", "N/A"),
        "created": f.get("created", "")[:10],
        "reporter": (f.get("reporter") or {}).get("displayName", "N/A"),
        "project": f.get("project", {}).get("name", "?"),
        "comments": comments,
        "attachments": [
            {
                "id": a.get("id"),
                "filename": a.get("filename"),
                "mimeType": a.get("mimeType"),
                "size": a.get("size"),
            }
            for a in f.get("attachment") or []
        ],
    }

def download_attachments(auth, bug, out_dir):
    """Save each attachment to out_dir/<KEY>/ and record its local path on the bug."""
    target = Path(out_dir) / bug["key"]
    target.mkdir(parents=True, exist_ok=True)
    for att in bug["attachments"]:
        name = re.sub(r'[\\/:*?"<>|]', "_", att.get("filename") or "attachment")
        dest = target / f"{att['id']}-{name}"
        # redirect=false streams the bytes directly instead of redirecting to the media host.
        url = f"https://api.atlassian.com/ex/jira/{CLOUD_ID}/rest/api/3/attachment/content/{att['id']}?redirect=false"
        req = urllib.request.Request(url, headers={"Authorization": auth, "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req) as r:
                dest.write_bytes(r.read())
            att["path"] = str(dest)
        except urllib.error.HTTPError as e:
            att["error"] = f"HTTP {e.code}"

def post_comment(auth, key, text):
    """Post an Atlassian Document Format comment to a Jira issue."""
    url = f"https://api.atlassian.com/ex/jira/{CLOUD_ID}/rest/api/3/issue/{key}/comment"
    body = {
        "type": "doc", "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]
    }
    data = json.dumps({"body": body}).encode()
    req = urllib.request.Request(url, data=data, method="POST",
        headers={"Authorization": auth, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} posting comment: {e.read().decode()[:300]}")

def _save_fix_session(bugs, session_id="default"):
    """Persist numbered list for /fix 1,2 (sibling skill jira-fix). Non-fatal on error."""
    try:
        skills_root = Path(__file__).resolve().parents[2]
        fix_scripts = skills_root / "jira-fix" / "scripts"
        if str(fix_scripts) not in sys.path:
            sys.path.insert(0, str(fix_scripts))
        from fix_session import save_session, format_session_hint  # type: ignore

        path = save_session(
            [{"key": b["key"], "summary": b.get("summary", "")} for b in bugs],
            session_id=session_id,
        )
        return {"path": str(path), "hint": format_session_hint(session_id)}
    except Exception as e:
        return {"error": str(e)}


if __name__ == "__main__":
    args = sys.argv[1:]
    attachments_dir = None
    if "--attachments" in args:
        i = args.index("--attachments")
        if i + 1 >= len(args) or args[i + 1].startswith("--"):
            print(json.dumps({"error": "--attachments needs a directory"}))
            sys.exit(1)
        attachments_dir = args[i + 1]
        del args[i:i + 2]
    keys = [a for a in args if not a.startswith("--")]
    if not keys:
        print(json.dumps({"error": "usage: jira_analyze.py KEY1 KEY2 ... [--attachments DIR]"}))
        sys.exit(1)
    auth = get_auth_header()
    # If --post flag is present, also post analysis comments
    do_post = "--post" in args
    no_session = "--no-fix-session" in args
    bugs = [get_issue(auth, k) for k in keys]
    if attachments_dir:
        for bug in bugs:
            download_attachments(auth, bug, attachments_dir)
    session_meta = None if no_session else _save_fix_session(bugs)
    if do_post:
        out = {"bugs": bugs, "post_ready": True, "auth_ok": True}
        if session_meta is not None:
            out["fix_session"] = session_meta
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        if session_meta is not None:
            print(json.dumps({"bugs": bugs, "fix_session": session_meta}, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(bugs, ensure_ascii=False, indent=2))