#!/usr/bin/env python3
"""
Git Project Manager
-------------------
A small desktop app for maintaining your GitHub projects.

* Projects list on the left, command buttons on the right
* Import existing folders/repos, create new projects (+ GitHub repo), clone
* One-time GitHub login so git never asks for username/password again
* Buttons run git commands in the background and stream their output
* Per-project settings: choose which buttons to show and in what order
* Full log of every command that has been run

Standard library only (Tkinter). Requires Git to be installed.
Run with:  python git_project_manager.py
"""

import datetime
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

APP_NAME = "Git Project Manager"
APP_DIR = Path.home() / ".git_project_manager"
CONFIG_FILE = APP_DIR / "config.json"
LOG_FILE = APP_DIR / "command_log.jsonl"
MAX_LOGGED_OUTPUT = 20000
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # hide console flashes on Windows
GITHUB_RE = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")
TOKEN_URL = "https://github.com/settings/tokens/new?scopes=repo,workflow&description=Git%20Project%20Manager"

GITIGNORES = {
    "Python": "__pycache__/\n*.py[cod]\n.venv/\nvenv/\nbuild/\ndist/\n*.egg-info/\n.env\n.DS_Store\n",
    "Node": "node_modules/\ndist/\nbuild/\n.env\nnpm-debug.log*\n.DS_Store\n",
    "General": ".DS_Store\nThumbs.db\n.idea/\n.vscode/\n.env\n",
    "None": "",
}


# --------------------------------------------------------------------------- helpers

def git_env():
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"   # never hang waiting for a username/password
    env["GIT_MERGE_AUTOEDIT"] = "no"   # merges don't open an editor
    env["GIT_EDITOR"] = "true"         # nothing can wait on an editor in the background
    return env


def git_out(args, cwd=None, stdin=None, timeout=20):
    """Run a git command synchronously. Returns (exit_code, text)."""
    try:
        r = subprocess.run(
            ["git", *args], cwd=cwd or str(Path.home()), input=stdin,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=git_env(), timeout=timeout, creationflags=NO_WINDOW,
        )
        out = r.stdout if r.returncode == 0 else (r.stdout + r.stderr)
        return r.returncode, out.strip()
    except Exception as e:  # git missing, bad cwd, timeout…
        return 1, str(e)


def split_args(text):
    if os.name == "nt":  # keep Windows backslashes intact
        toks = shlex.split(text, posix=False)
        return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in toks]
    return shlex.split(text)


def quote_cmd(argv):
    return " ".join(shlex.quote(a) for a in argv)


def slugify(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip("-")


def parse_github(url):
    m = GITHUB_RE.search(url or "")
    return (m.group(1), m.group(2)) if m else None


def get_github_token():
    """Ask git's credential helper for the stored GitHub token."""
    code, out = git_out(["credential", "fill"], stdin="protocol=https\nhost=github.com\n\n")
    if code == 0:
        for line in out.splitlines():
            if line.startswith("password="):
                return line[len("password="):]
    raise RuntimeError("No GitHub token is stored yet. Open Git ▸ GitHub Login… and save a personal access token.")


def github_api(method, path, token, payload=None, timeout=30):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "git-project-manager",
        "Content-Type": "application/json",
    }
    if token:  # public repos can be read without a token
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        "https://api.github.com" + path, method=method,
        data=json.dumps(payload).encode() if payload is not None else None, headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        try:
            info = json.loads(e.read())
            msg = info.get("message", "")
            errs = "; ".join(x.get("message", str(x)) if isinstance(x, dict) else str(x)
                             for x in info.get("errors", []))
            msg = f"{msg} ({errs})" if errs else msg
        except Exception:
            msg = e.reason
        raise RuntimeError(f"GitHub API error {e.code}: {msg}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Could not reach GitHub: {e.reason}")


ACTIVE_RUN_STATES = {"queued", "in_progress", "waiting", "requested", "pending"}


def try_github_token():
    try:
        return get_github_token()
    except RuntimeError:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_download(url, token, dest, accept="application/octet-stream", progress=None):
    """Download a release file or build artifact to dest.
    GitHub replies with a redirect to its file storage; that link is followed WITHOUT the token."""
    headers = {"User-Agent": "git-project-manager", "Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        try:
            resp = urllib.request.build_opener(_NoRedirect).open(urllib.request.Request(url, headers=headers), timeout=30)
        except urllib.error.HTTPError as e:
            if e.code not in (301, 302, 303, 307, 308) or not e.headers.get("Location"):
                raise
            resp = urllib.request.urlopen(urllib.request.Request(
                e.headers["Location"], headers={"User-Agent": "git-project-manager"}), timeout=60)
    except urllib.error.HTTPError as e:
        hint = " — log in with 🔑 GitHub login" if e.code in (401, 403, 404) and not token else ""
        raise RuntimeError(f"HTTP {e.code} {e.reason}{hint}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Could not reach GitHub: {e.reason}")
    total = int(resp.headers.get("Content-Length") or 0)
    tmp, done = dest + ".part", 0
    try:
        with resp, open(tmp, "wb") as f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def time_ago(iso):
    try:
        t = datetime.datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return ""
    s = (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return t.astimezone().strftime("%Y-%m-%d")


def resource_path(name):
    """Path to a file shipped with the app — works from source and from a PyInstaller binary."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def open_path(path):
    if os.name == "nt":
        os.startfile(path)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def credential_helper_options():
    if os.name == "nt":
        return ["manager", "wincred", "store"]
    if sys.platform == "darwin":
        return ["osxkeychain", "store", "cache --timeout=86400"]
    return ["store", "cache --timeout=86400"]


def S(argv=None, cwd=None, stdin=None, label=None, func=None, project=None):
    """One step of work: either a command (argv) or a Python function (func).
    `project` overrides the project the whole run belongs to (used by Check all status)."""
    return {"argv": argv, "cwd": cwd, "stdin": stdin, "label": label, "func": func, "project": project}


def F(key, label, default="", kind="entry", **kw):
    """A form field for FormDialog. kind: entry | password | text | check | combo | folder."""
    return dict(key=key, label=label, default=default, kind=kind, **kw)


def local_branches(path):
    code, out = git_out(["branch", "--format=%(refname:short)"], path)
    return out.splitlines() if code == 0 and out else []


def current_branch(path):
    code, out = git_out(["branch", "--show-current"], path)
    return out if code == 0 else ""


def origin_url(path):
    code, out = git_out(["remote", "get-url", "origin"], path)
    return out if code == 0 else ""


# --------------------------------------------------------------------------- command buttons
# Each builder gets (app, project) and returns a list of steps, (steps, on_done), or None to cancel.

def b_status(app, p):
    return [S(["git", "status"])]


def b_init(app, p):
    return [S(["git", "init", "-b", "main"])]


def forced(app, title):
    return f"{title}  (FORCE)" if app.forcing else title


def b_add(app, p):
    r = app.ask(forced(app, "git add"), [F("paths", "Files to add", ".",
                              hint="Space-separated paths. '.' adds everything in the folder.")])
    if not r:
        return None
    return [S(["git", "add", *(["-f"] if app.forcing else []), "--", *(split_args(r["paths"]) or ["."])])]


def b_commit(app, p):
    r = app.ask("git commit", [
        F("message", "Commit message", kind="text"),
        F("add_all", "Stage all changes first (git add -A)", False, "check"),
        F("amend", "Amend the previous commit", False, "check"),
    ])
    if not r:
        return None
    if not r["message"] and not r["amend"]:
        messagebox.showerror(APP_NAME, "A commit message is required.", parent=app)
        return None
    steps = [S(["git", "add", "-A"])] if r["add_all"] else []
    argv = ["git", "commit"]
    if r["amend"]:
        argv.append("--amend")
        if not r["message"]:
            argv.append("--no-edit")
    if r["message"]:
        argv += ["-m", r["message"]]
    return steps + [S(argv)]


def b_push(app, p):
    if app.forcing:
        return [S(["git", "push", "--force-with-lease", "-u", "origin", "HEAD"])]
    return [S(["git", "push", "-u", "origin", "HEAD"])]


def b_pull(app, p):
    if app.forcing:
        return [S(["git", "fetch", "origin"]), S(["git", "reset", "--hard", "@{u}"])]
    code, _ = git_out(["config", "pull.rebase"], p["path"])
    return [S(["git", "pull"] if code == 0 else ["git", "pull", "--no-rebase"])]


def b_fetch(app, p):
    return [S(["git", "fetch", "--all", "--prune"])]


def b_branch(app, p):
    r = app.ask(forced(app, "git branch"), [
        F("name", "New branch name", hint="Leave blank to just list all branches."),
        F("switch", "Switch to the new branch", True, "check"),
    ])
    if not r:
        return None
    if not r["name"]:
        return [S(["git", "branch", "-a", "-vv"])]
    if app.forcing:
        return [S(["git", "switch", "-C", r["name"]] if r["switch"] else ["git", "branch", "-f", r["name"]])]
    return [S(["git", "switch", "-c", r["name"]] if r["switch"] else ["git", "branch", r["name"]])]


def b_switch(app, p):
    branches = local_branches(p["path"])
    r = app.ask(forced(app, "git switch"), [F("name", "Branch", current_branch(p["path"]), "combo", values=branches)])
    if not r or not r["name"]:
        return None
    return [S(["git", "switch", *(["--discard-changes"] if app.forcing else []), r["name"]])]


def b_merge(app, p):
    cur = current_branch(p["path"])
    others = [b for b in local_branches(p["path"]) if b != cur]
    r = app.ask("git merge", [F("name", f"Merge into '{cur}' from", others[0] if others else "", "combo", values=others)])
    if not r or not r["name"]:
        return None
    return [S(["git", "merge", r["name"]])]


def b_remote(app, p):
    cur = origin_url(p["path"])
    r = app.ask("git remote add origin", [F("url", "Remote URL", cur,
               hint="e.g. https://github.com/you/repo.git — leave blank to just list remotes.")])
    if not r:
        return None
    url = r["url"]
    if not url or url == cur:
        return [S(["git", "remote", "-v"])]
    if cur:
        if not messagebox.askyesno(APP_NAME, f"'origin' already points to:\n{cur}\n\nReplace it with:\n{url}?", parent=app):
            return None
        return [S(["git", "remote", "set-url", "origin", url]), S(["git", "remote", "-v"])]
    return [S(["git", "remote", "add", "origin", url]), S(["git", "remote", "-v"])]


def b_clone(app, p):
    default_parent = str(Path(p["path"]).parent) if p else app.config_data.get("default_parent", str(Path.home()))
    r = app.ask("git clone", [
        F("url", "Repository URL", hint="e.g. https://github.com/owner/repo.git"),
        F("parent", "Clone into folder", default_parent, "folder"),
        F("name", "Folder name", hint="Optional — defaults to the repository name."),
    ])
    if not r or not r["url"]:
        return None
    name = r["name"] or re.sub(r"\.git$", "", re.split(r"[/:]", r["url"].rstrip("/"))[-1])
    dest = Path(r["parent"]).expanduser() / name
    if dest.exists() and any(dest.iterdir()):
        messagebox.showerror(APP_NAME, f"{dest} already exists and is not empty.", parent=app)
        return None
    Path(r["parent"]).expanduser().mkdir(parents=True, exist_ok=True)

    def done(ok):
        if ok:
            app.add_project(dest)
    return [S(["git", "clone", r["url"], str(dest)], cwd=str(Path(r["parent"]).expanduser()))], done


# ---- version dropdown (Tag + Release dialogs)
# Tags are grouped by their naming scheme, so "desktop-v1.4.0" and "android-v2.3.7" each get
# their own "next version" suggestions. Pre-release endings (-beta.1, -rc2…) stay in the same group.
VERSION_RE = re.compile(r"^(?P<pre>.*?)(?P<maj>\d+)\.(?P<min>\d+)(?:\.(?P<pat>\d+))?(?P<suf>.*)$")
PRERELEASE_RE = re.compile(r"^(?P<grp>.*?)(?P<prer>[-.]?(?:alpha|beta|rc|pre|preview|dev)[.-]?\d*)$", re.I)


def parse_version(tag):
    m = VERSION_RE.match(tag)
    if not m:
        return None
    pm = PRERELEASE_RE.match(m["suf"])
    suffix, prer = (pm["grp"], pm["prer"]) if pm else (m["suf"], "")
    nums = (int(m["maj"]), int(m["min"]), int(m["pat"]) if m["pat"] is not None else None)
    return {"prefix": m["pre"], "suffix": suffix, "prer": prer, "nums": nums,
            "group": f"{m['pre']}…{suffix}", "key": (nums[0], nums[1], nums[2] or 0, 0 if prer else 1)}


def next_versions(v):
    """Suggested next tags after version v, keeping its naming style."""
    def fmt(*nums):
        return v["prefix"] + ".".join(str(n) for n in nums if n is not None) + v["suffix"]
    maj, mi, pa = v["nums"]
    out = [(fmt(maj, mi, pa), "final release")] if v["prer"] else []
    if pa is not None:
        out.append((fmt(maj, mi, pa + 1), "next patch"))
        out += [(fmt(maj, mi + 1, 0), "next minor"), (fmt(maj + 1, 0, 0), "next major")]
    else:
        out += [(fmt(maj, mi + 1), "next minor"), (fmt(maj + 1, 0), "next major")]
    return out


def first_word(text):
    """Dropdown entries are 'tag    description'; tags never contain spaces."""
    parts = (text or "").split()
    return parts[0] if parts else ""


def version_choices(app, path, for_release=False):
    """Existing tags and GitHub releases plus suggested next versions per group.
    Returns (dropdown values, default tag, releases by tag, note about what couldn't be loaded)."""
    app.config(cursor="watch")
    app.update_idletasks()
    try:
        tags = {}  # newest first
        code, out = git_out(["for-each-ref", "--sort=-creatordate",
                             "--format=%(refname:short)\t%(creatordate:short)", "refs/tags"], path)
        if code == 0:
            for line in out.splitlines():
                name, _, date = line.partition("\t")
                if name:
                    tags[name] = date
        releases, note = {}, ""
        gh = parse_github(origin_url(path))
        if gh:
            try:
                try:
                    token = get_github_token()
                except RuntimeError:
                    token = None
                for page in range(1, 6):
                    batch = github_api("GET", f"/repos/{gh[0]}/{gh[1]}/releases?per_page=100&page={page}",
                                       token, timeout=10)
                    for rel in batch:
                        releases.setdefault(rel["tag_name"], rel)
                    if len(batch) < 100:
                        break
            except RuntimeError as e:
                note = f"Couldn't load releases from GitHub ({e}) — showing local tags only."
        else:
            note = "No GitHub remote — showing local tags only."
    finally:
        app.config(cursor="")

    def rel_date(name):
        rel = releases.get(name)
        return ((rel.get("published_at") or rel.get("created_at") or "")[:10]) if rel else tags.get(name, "")

    def describe(name):
        rel = releases.get(name)
        if not rel:
            return f"tag only, no release  {tags.get(name, '')}".rstrip()
        kind = "draft release" if rel.get("draft") else "pre-release" if rel.get("prerelease") else "released"
        return f"{kind}  {rel_date(name)}".rstrip()

    names = set(tags) | set(releases)
    groups, other = {}, []
    for name in names:
        v = parse_version(name)
        if v:
            groups.setdefault(v["group"], []).append((v, name))
        else:
            other.append(name)

    def row(tag, text):
        return f"{tag}      {text}"

    values, default = [], ""
    if for_release:
        newest = next(iter(tags), None)
        if newest and newest not in releases:
            default = newest  # you just made a tag with the Tag button — release that one
    # groups with the most recent activity first
    for gname, items in sorted(groups.items(), key=lambda kv: max(rel_date(n) for _, n in kv[1]), reverse=True):
        items.sort(key=lambda x: x[0]["key"], reverse=True)
        latest_v, latest_name = items[0]
        for tag, why in next_versions(latest_v):
            if tag not in names:
                values.append(row(tag, f"→ {why} for {gname}  (latest: {latest_name})"))
                default = default or tag
        values += [row(n, describe(n)) for _, n in items[:5]]
    values += [row(n, describe(n)) for n in sorted(other)[:10]]
    return values, default, releases, note


def b_tag(app, p):
    values, _, _, note = version_choices(app, p["path"])
    r = app.ask(forced(app, "git tag"), [
        F("name", "Tag name", kind="combo", values=values, first_word=True, width=64,
          hint="Open the list for the next version of each group, or type your own (e.g. v1.2.0).\n"
               "Leave blank to list existing tags." + (f"\n{note}" if note else "")),
        F("message", "Message", hint="Optional annotation (defaults to the tag name)."),
        F("push", "Push the tag to GitHub", True, "check"),
    ])
    if not r:
        return None
    r["name"] = first_word(r["name"])
    if not r["name"]:
        return [S(["git", "tag", "-n", "--sort=-creatordate"])]
    f = ["-f"] if app.forcing else []
    steps = [S(["git", "tag", "-a", *f, r["name"], "-m", r["message"] or r["name"]])]
    if r["push"]:
        steps.append(S(["git", "push", *(["--force"] if app.forcing else []), "origin", f"refs/tags/{r['name']}"]))
    return steps


def b_release(app, p):
    gh = parse_github(origin_url(p["path"]))
    if not gh:
        messagebox.showerror(APP_NAME, "This project has no GitHub remote named 'origin'.\n"
                             "Use 'Remote add origin' first.", parent=app)
        return None
    values, default, releases, note = version_choices(app, p["path"], for_release=True)
    r = app.ask("Create GitHub release", [
        F("tag", "Tag", default or "v1.0.0", "combo", values=values, first_word=True, width=64,
          hint="Open the list to see existing releases and the next version of each group, or type your own.\n"
               "An existing tag is pushed first; a new tag is created on GitHub from the current branch."
               + (f"\n{note}" if note else "")),
        F("title", "Title", hint="Defaults to the tag."),
        F("notes", "Release notes", kind="text"),
        F("generate", "Auto-generate notes from commits", True, "check"),
        F("draft", "Save as draft", False, "check"),
        F("prerelease", "Mark as pre-release", False, "check"),
    ])
    tag = first_word(r["tag"]) if r else ""
    if not tag:
        return None
    if tag in releases:
        if messagebox.askyesno(APP_NAME, f"A release for {tag} already exists.\n\nOpen it on GitHub?", parent=app):
            webbrowser.open(releases[tag].get("html_url") or f"https://github.com/{gh[0]}/{gh[1]}/releases")
        return None
    owner, repo = gh
    tag_exists = git_out(["rev-parse", "-q", "--verify", f"refs/tags/{tag}"], p["path"])[0] == 0
    payload = {"tag_name": tag, "name": r["title"] or tag, "body": r["notes"], "draft": r["draft"],
               "prerelease": r["prerelease"], "generate_release_notes": r["generate"]}
    branch = current_branch(p["path"])
    if not tag_exists and branch:
        payload["target_commitish"] = branch
    steps = [S(["git", "push", "origin", f"refs/tags/{tag}"])] if tag_exists else []

    def create():
        data = github_api("POST", f"/repos/{owner}/{repo}/releases", get_github_token(), payload)
        return f"Release created: {data.get('html_url')}"
    steps.append(S(func=create, label=f"GitHub API: create release {tag} on {owner}/{repo}"))
    return steps


def b_log(app, p):
    return [S(["git", "log", "--oneline", "--graph", "--decorate", "-n", "40"])]


def b_diff(app, p):
    return [S(["git", "diff", "--stat"]), S(["git", "diff"])]


def b_stash(app, p):
    r = app.ask("git stash", [
        F("action", "Action", "push", "combo", values=["push", "pop", "apply", "list", "drop"]),
        F("message", "Message (push only)"),
    ])
    if not r:
        return None
    argv = ["git", "stash", r["action"] or "push"]
    if argv[2] == "push" and r["message"]:
        argv += ["-m", r["message"]]
    return [S(argv)]


def b_custom(app, p):
    r = app.ask("Run any command", [F("cmd", "Command", "git ",
               hint="Any git (or gh) command, e.g.  git log -p -2   or   git branch -d old-feature.\n"
                    "Commands that need an editor or interactive input are not supported.")])
    if not r:
        return None
    argv = split_args(r["cmd"])
    if not argv or argv == ["git"]:
        return None
    if argv[0] not in ("git", "gh"):
        argv = ["git", *argv]
    return [S(argv)]


def b_open_web(app, p):
    gh = parse_github(origin_url(p["path"]))
    if not gh:
        messagebox.showerror(APP_NAME, "This project has no GitHub remote named 'origin'.", parent=app)
    else:
        webbrowser.open(f"https://github.com/{gh[0]}/{gh[1]}")
    return None


def b_cleanup(app, p):
    app.cleanup_artifacts([p])
    return None


# ---- Actions artifacts: cleanup and storage
CLEANUP_MODES = {
    "Everything except the newest build": "keep_newest",
    "All build artifacts": "all",
    "Artifacts older than 7 days": 7,
    "Artifacts older than 30 days": 30,
}


def list_live_artifacts(owner, repo, token):
    """All build artifacts of a repository that still take up storage (expired ones are already gone)."""
    arts = []
    for page in range(1, 51):
        data = github_api("GET", f"/repos/{owner}/{repo}/actions/artifacts?per_page=100&page={page}", token, timeout=20)
        batch = data.get("artifacts", [])
        arts += batch
        if len(batch) < 100:
            break
    return [a for a in arts if not a.get("expired")]


def artifacts_to_delete(arts, mode):
    if mode == "all":
        return list(arts)
    if mode == "keep_newest":
        if not arts:
            return []
        newest = max(arts, key=lambda a: a.get("created_at") or "")
        keep_run = (newest.get("workflow_run") or {}).get("id")
        return [a for a in arts if a is not newest and
                (keep_run is None or (a.get("workflow_run") or {}).get("id") != keep_run)]
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=mode)).isoformat()
    return [a for a in arts if (a.get("created_at") or "").replace("Z", "+00:00") < cutoff]


def status_summary(projects):
    """One line per project: uncommitted changes and how far ahead/behind GitHub it is."""
    lines = []
    for p in projects:
        path = p["path"]
        _, changes = git_out(["status", "--porcelain"], path)
        parts = []
        n = len(changes.splitlines()) if changes else 0
        if n:
            parts.append(f"{n} uncommitted change{'s' if n != 1 else ''}")
        code, ab = git_out(["rev-list", "--left-right", "--count", "HEAD...@{u}"], path)
        if code == 0 and len(ab.split()) == 2:
            ahead, behind = (int(x) for x in ab.split())
            if ahead:
                parts.append(f"{ahead} commit{'s' if ahead != 1 else ''} to push")
            if behind:
                parts.append(f"{behind} commit{'s' if behind != 1 else ''} to pull")
        else:
            parts.append("no upstream branch")
        lines.append(f"{'✔' if not parts else '•'} {p['name']}: {', '.join(parts) or 'clean and in sync'}")
    return "\n".join(lines)


# force = (short hover text, warning shown in the confirmation popup)
COMMANDS = {
    "status":   dict(label="Status",            desc="git status — show what changed", build=b_status),
    "add":      dict(label="Add",               desc="git add — stage files for the next commit", build=b_add,
                     force=("git add -f — also add files your .gitignore excludes",
                            "Force-add stages files even when .gitignore excludes them — build output, "
                            "large files, or secrets such as .env files. Make sure you really want "
                            "them in the repository.")),
    "commit":   dict(label="Commit",            desc="git commit — save staged changes", build=b_commit),
    "push":     dict(label="Push",              desc="git push — upload commits to GitHub", build=b_push,
                     force=("git push --force-with-lease — overwrite the branch on GitHub",
                            "Force-push replaces the branch on GitHub with your local version. Commits on "
                            "GitHub that you don't have locally will be removed.\n\n"
                            "(--force-with-lease still refuses if someone else pushed since your last fetch.)")),
    "pull":     dict(label="Pull",              desc="git pull — download and merge changes", build=b_pull,
                     force=("Discard local work and match GitHub exactly (fetch + reset --hard)",
                            "Force-pull fetches from GitHub and runs git reset --hard to match it.\n\n"
                            "ALL uncommitted changes to tracked files and ANY local commits that are not "
                            "on GitHub will be permanently lost.")),
    "fetch":    dict(label="Fetch",             desc="git fetch --all --prune", build=b_fetch),
    "branch":   dict(label="Branch",            desc="git branch — create or list branches", build=b_branch,
                     force=("git switch -C / branch -f — recreate a branch that already exists",
                            "If a branch with this name already exists, it is reset to the current commit. "
                            "Commits that were only on the old branch may be lost.")),
    "switch":   dict(label="Switch branch",     desc="git switch — change the current branch", build=b_switch,
                     force=("git switch --discard-changes — switch and throw away local edits",
                            "Switching with force throws away ALL uncommitted changes to tracked files "
                            "in this project.")),
    "merge":    dict(label="Merge",             desc="git merge — merge another branch in", build=b_merge),
    "tag":      dict(label="Tag",               desc="git tag — create (and push) a version tag", build=b_tag,
                     force=("git tag -f — move an existing tag (and force-push it)",
                            "Force-tagging moves an existing tag to the current commit and force-pushes it "
                            "to GitHub. Anything that uses the old tag, such as a release, will now point "
                            "to a different commit.")),
    "release":  dict(label="Release",           desc="Create a GitHub release from a tag", build=b_release),
    "log":      dict(label="History",           desc="git log — recent commits", build=b_log),
    "diff":     dict(label="Diff",              desc="git diff — unstaged changes", build=b_diff),
    "stash":    dict(label="Stash",             desc="git stash — park changes temporarily", build=b_stash),
    "remote":   dict(label="Remote add origin", desc="git remote add origin <url>", build=b_remote),
    "init":     dict(label="Init",              desc="git init — make this folder a repository", build=b_init, needs_repo=False),
    "clone":    dict(label="Clone",             desc="git clone — copy a repository from a URL", build=b_clone,
                     needs_repo=False, needs_project=False),
    "open_web": dict(label="Open on GitHub",    desc="Open the repository page in your browser", build=b_open_web),
    "cleanup":  dict(label="Clean up artifacts", desc="Delete old GitHub Actions build artifacts to free storage",
                     build=b_cleanup),
    "custom":  dict(label="Custom command…",   desc="Run any git command", build=b_custom, needs_repo=False),
}
COMMAND_ORDER = list(COMMANDS)
DEFAULT_VISIBLE = {"status", "add", "commit", "push", "pull", "branch", "switch",
                   "tag", "release", "log", "remote", "custom", "cleanup"}


def normalize_buttons(buttons):
    """Return a full [[key, visible], …] list in the saved order, adding any new commands."""
    out, seen = [], set()
    for item in buttons or []:
        try:
            key, vis = item[0], bool(item[1])
        except (TypeError, IndexError):
            continue
        if key in COMMANDS and key not in seen:
            out.append([key, vis])
            seen.add(key)
    for key in COMMAND_ORDER:
        if key not in seen:
            out.append([key, key in DEFAULT_VISIBLE])
    return out


# --------------------------------------------------------------------------- dialogs

class FormDialog(tk.Toplevel):
    """Small modal form. .result is a dict of values, or None if cancelled."""

    def __init__(self, parent, title, fields, intro=None, ok_text="OK", extra_button=None):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.result = None
        self.vars, self.texts = {}, {}
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        row, first = 0, None
        if intro:
            ttk.Label(body, text=intro, wraplength=460, justify="left").grid(
                row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))
            row = 1
        for f in fields:
            kind, key = f["kind"], f["key"]
            if kind == "check":
                v = tk.BooleanVar(value=bool(f["default"]))
                ttk.Checkbutton(body, text=f["label"], variable=v).grid(row=row, column=1, columnspan=2, sticky="w", pady=2)
                self.vars[key] = v
            else:
                ttk.Label(body, text=f["label"]).grid(row=row, column=0, sticky="nw", padx=(0, 10), pady=4)
                if kind == "text":
                    w = tk.Text(body, width=52, height=6, wrap="word", undo=True)
                    w.insert("1.0", f["default"])
                    w.bind("<Control-Return>", self._ok)
                    w.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)
                    self.texts[key] = w
                else:
                    v = tk.StringVar(value=f["default"])
                    if kind == "combo":
                        w = ttk.Combobox(body, textvariable=v, values=f.get("values", []),
                                         width=f.get("width", 50), height=20,
                                         state="readonly" if f.get("readonly") else "normal")
                        if f.get("first_word"):  # picking "v1.2.3   next patch…" leaves just "v1.2.3"
                            w.bind("<<ComboboxSelected>>", lambda e, v=v: v.set(first_word(v.get())))
                    else:
                        w = ttk.Entry(body, textvariable=v, width=52, show="•" if kind == "password" else "")
                    w.grid(row=row, column=1, columnspan=1 if kind == "folder" else 2, sticky="ew", pady=4)
                    w.bind("<Return>", self._ok)
                    if kind == "folder":
                        ttk.Button(body, text="Browse…", command=lambda v=v: self._browse(v)).grid(
                            row=row, column=2, padx=(6, 0))
                    self.vars[key] = v
                if first is None:
                    first = w
            if f.get("hint"):
                row += 1
                ttk.Label(body, text=f["hint"], foreground="gray", wraplength=440, justify="left").grid(
                    row=row, column=1, columnspan=2, sticky="w")
            row += 1
        body.columnconfigure(1, weight=1)

        bar = ttk.Frame(self, padding=(14, 0, 14, 14))
        bar.pack(fill="x")
        if extra_button:
            ttk.Button(bar, text=extra_button[0], command=extra_button[1]).pack(side="left")
        ttk.Button(bar, text=ok_text, command=self._ok).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=6)
        self.bind("<Escape>", lambda e: self.destroy())

        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_reqwidth()) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_reqheight()) // 3
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        try:
            self.wait_visibility()
            self.grab_set()
        except tk.TclError:
            pass
        if first is not None:
            first.focus_set()
        self.wait_window(self)

    def _browse(self, var):
        d = filedialog.askdirectory(parent=self, initialdir=var.get() or str(Path.home()))
        if d:
            var.set(d)

    def _ok(self, *_):
        res = {k: (v.get() if isinstance(v, tk.BooleanVar) else v.get().strip()) for k, v in self.vars.items()}
        res.update({k: t.get("1.0", "end-1c").strip() for k, t in self.texts.items()})
        self.result = res
        self.destroy()
        return "break"


class SettingsDialog(tk.Toplevel):
    """Per-project settings: which buttons to show, in what order, plus the command log."""

    def __init__(self, app, project):
        super().__init__(app)
        self.app, self.project = app, project
        self.items = [list(x) for x in normalize_buttons(project["buttons"])]
        self.title(f"Settings — {project['name']}")
        self.transient(app)
        self.geometry("540x620")
        self.minsize(460, 460)

        outer = ttk.Frame(self, padding=14)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="Project name").grid(row=0, column=0, sticky="w")
        self.name_var = tk.StringVar(value=project["name"])
        ttk.Entry(outer, textvariable=self.name_var).grid(row=0, column=1, columnspan=2, sticky="ew", pady=4)
        ttk.Label(outer, text=project["path"], foreground="gray").grid(row=1, column=1, columnspan=2, sticky="w")

        ttk.Label(outer, text="Command buttons — double-click to show/hide, use the arrows to reorder:").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(14, 4))
        self.lb = tk.Listbox(outer, activestyle="none", exportselection=False, height=16)
        self.lb.grid(row=3, column=0, columnspan=2, sticky="nsew")
        self.lb.bind("<Double-Button-1>", lambda e: self.toggle())
        self.lb.bind("<space>", lambda e: self.toggle())
        side = ttk.Frame(outer)
        side.grid(row=3, column=2, sticky="n", padx=(8, 0))
        for text, cmd in [("Show / hide", self.toggle), ("▲ Move up", lambda: self.move(-1)),
                          ("▼ Move down", lambda: self.move(1)), ("Show all", self.show_all),
                          ("Reset to default", self.reset)]:
            ttk.Button(side, text=text, command=cmd, width=16).pack(fill="x", pady=2)

        shared = app.config_data.get("default_buttons")
        # Ticked when this project's order is the one shared with all projects.
        self.was_shared = bool(shared) and [k for k, _ in normalize_buttons(shared)] == [k for k, _ in self.items]
        self.share_var = tk.BooleanVar(value=self.was_shared)
        ttk.Checkbutton(outer, text="Use this button order for all projects, including new ones",
                        variable=self.share_var).grid(row=4, column=0, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Label(outer, foreground="gray", wraplength=470, justify="left",
                  text="Other projects keep their own show/hide choices and only change order. "
                       "New projects copy this project's buttons exactly.").grid(
            row=5, column=0, columnspan=3, sticky="w", padx=(22, 0))

        outer.columnconfigure(1, weight=1)
        outer.rowconfigure(3, weight=1)

        bar = ttk.Frame(self, padding=(14, 0, 14, 14))
        bar.pack(fill="x")
        ttk.Button(bar, text="📜 View command log", command=lambda: LogViewer(app, project["name"])).pack(side="left")
        ttk.Button(bar, text="Remove project", command=self.remove).pack(side="left", padx=6)
        ttk.Button(bar, text="Save", command=self.save).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=6)
        self.bind("<Escape>", lambda e: self.destroy())
        self.refresh()

    def refresh(self, select=None):
        self.lb.delete(0, "end")
        for key, vis in self.items:
            self.lb.insert("end", f"{'☑' if vis else '☐'}   {COMMANDS[key]['label']}")
            self.lb.itemconfig("end", foreground="" if vis else "gray")
        if select is not None:
            self.lb.selection_set(select)
            self.lb.see(select)

    def _sel(self):
        s = self.lb.curselection()
        return s[0] if s else None

    def toggle(self):
        i = self._sel()
        if i is not None:
            self.items[i][1] = not self.items[i][1]
            self.refresh(i)

    def move(self, d):
        i = self._sel()
        if i is None or not 0 <= i + d < len(self.items):
            return
        self.items[i], self.items[i + d] = self.items[i + d], self.items[i]
        self.refresh(i + d)

    def show_all(self):
        for it in self.items:
            it[1] = True
        self.refresh()

    def reset(self):
        self.items = normalize_buttons(None)
        self.refresh()

    def save(self):
        if self.share_var.get():
            order = [k for k, _ in self.items]
            others = [p for p in self.app.config_data["projects"]
                      if p is not self.project and [k for k, _ in p["buttons"]] != order]
            if others and not messagebox.askyesno(
                    APP_NAME, f"Change the button order in {len(others)} other project"
                              f"{'s' if len(others) != 1 else ''} to match this one?", parent=self):
                return
            for p in others:
                visible = dict(p["buttons"])
                p["buttons"] = [[k, visible.get(k, k in DEFAULT_VISIBLE)] for k in order]
            self.app.config_data["default_buttons"] = [list(x) for x in self.items]
        elif self.was_shared:  # unticked: new projects go back to the standard layout
            self.app.config_data.pop("default_buttons", None)
        self.project["buttons"] = self.items
        self.project["name"] = self.name_var.get().strip() or self.project["name"]
        self.app.save_config()
        self.app.refresh_project_list()
        self.app.select_project(self.project)
        self.destroy()

    def remove(self):
        if messagebox.askyesno(APP_NAME, f"Remove '{self.project['name']}' from the list?\n\n"
                               "The folder and repository on disk are not touched.", parent=self):
            self.app.remove_project(self.project)
            self.destroy()


class LogViewer(tk.Toplevel):
    """Shows every command that has been run, newest first."""

    def __init__(self, app, project_name=None):
        super().__init__(app)
        self.app = app
        self.title("Command log")
        self.geometry("940x620")

        top = ttk.Frame(self, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Show:").pack(side="left")
        names = ["All projects", "(global)"] + [p["name"] for p in app.config_data["projects"]]
        self.filter_var = tk.StringVar(value=project_name or "All projects")
        cb = ttk.Combobox(top, textvariable=self.filter_var, values=names, state="readonly", width=28)
        cb.pack(side="left", padx=6)
        cb.bind("<<ComboboxSelected>>", lambda e: self.load())
        self.failed_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Failures only", variable=self.failed_only, command=self.load).pack(side="left", padx=6)
        ttk.Button(top, text="Clear log…", command=self.clear).pack(side="right")
        ttk.Button(top, text="Open log folder", command=lambda: open_path(str(APP_DIR))).pack(side="right", padx=6)
        ttk.Button(top, text="Refresh", command=self.load).pack(side="right")

        pw = ttk.PanedWindow(self, orient="vertical")
        pw.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        tf = ttk.Frame(pw)
        cols = ("time", "project", "command", "exit", "dur")
        self.tree = ttk.Treeview(tf, columns=cols, show="headings", selectmode="browse")
        for c, text, w, st in [("time", "Time", 150, False), ("project", "Project", 140, False),
                               ("command", "Command", 460, True), ("exit", "Exit", 50, False),
                               ("dur", "Seconds", 70, False)]:
            self.tree.heading(c, text=text)
            self.tree.column(c, width=w, stretch=st, anchor="w")
        self.tree.tag_configure("fail", foreground="#c0392b")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.show)
        pw.add(tf, weight=3)

        df = ttk.Frame(pw)
        self.detail = tk.Text(df, wrap="none", font=tkfont.nametofont("TkFixedFont"), height=10)
        dsb = ttk.Scrollbar(df, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=dsb.set)
        self.detail.pack(side="left", fill="both", expand=True)
        dsb.pack(side="right", fill="y")
        pw.add(df, weight=2)
        self.entries = []
        self.load()

    def load(self):
        entries = []
        try:
            with LOG_FILE.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        entries.append(json.loads(line))
                    except ValueError:
                        pass
        except FileNotFoundError:
            pass
        flt = self.filter_var.get()
        entries.reverse()
        if flt != "All projects":
            entries = [e for e in entries if e.get("project") == flt]
        if self.failed_only.get():
            entries = [e for e in entries if e.get("exit_code") != 0]
        self.entries = entries
        self.tree.delete(*self.tree.get_children())
        for i, e in enumerate(entries):
            self.tree.insert("", "end", iid=str(i), tags=("fail",) if e.get("exit_code") != 0 else (),
                             values=(e.get("time", "").replace("T", " "), e.get("project", ""), e.get("command", ""),
                                     e.get("exit_code", ""), e.get("duration", "")))
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", f"{len(entries)} command(s). Select one to see its output.")

    def show(self, _=None):
        sel = self.tree.selection()
        if not sel:
            return
        e = self.entries[int(sel[0])]
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", f"Time:     {e.get('time')}\nProject:  {e.get('project')}\n"
                                  f"Folder:   {e.get('cwd')}\nCommand:  {e.get('command')}\n"
                                  f"Exit:     {e.get('exit_code')}   ({e.get('duration')} s)\n"
                                  f"{'-' * 70}\n{e.get('output', '')}")

    def clear(self):
        if messagebox.askyesno(APP_NAME, "Delete the entire command log for all projects?", parent=self):
            with self.app.log_lock:
                try:
                    LOG_FILE.unlink()
                except FileNotFoundError:
                    pass
            self.load()


class Toast(tk.Toplevel):
    """A small notification in the bottom-right corner of the screen that closes by itself."""
    stack = []
    COLORS = {"info": "#2f81f7", "ok": "#2da44e", "err": "#cf222e", "busy": "#bf8700"}

    def __init__(self, app, title, text, kind="info", action=None, timeout=12000):
        super().__init__(app)
        self.overrideredirect(True)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        bg = "#ffffff"
        outer = tk.Frame(self, bg="#d0d7de", padx=1, pady=1)
        outer.pack(fill="both", expand=True)
        tk.Frame(outer, bg=self.COLORS.get(kind, self.COLORS["info"]), width=6).pack(side="left", fill="y")
        body = tk.Frame(outer, bg=bg, padx=12, pady=10)
        body.pack(side="left", fill="both", expand=True)
        tk.Label(body, text=title, bg=bg, fg="#1f2328", font=app.head_font, anchor="w",
                 justify="left", wraplength=340).pack(fill="x")
        tk.Label(body, text=text, bg=bg, fg="#57606a", anchor="w", justify="left",
                 wraplength=340).pack(fill="x", pady=(2, 0))
        btns = tk.Frame(body, bg=bg)
        btns.pack(fill="x", pady=(8, 0))
        if action:
            ttk.Button(btns, text=action[0], command=lambda: (action[1](), self.close())).pack(side="left")
        ttk.Button(btns, text="Dismiss", command=self.close).pack(side="right")
        Toast.stack.append(self)
        while len(Toast.stack) > 4:
            Toast.stack[0].close()
        Toast._restack()
        self.after(timeout, self.close)
        try:
            app.bell()
        except tk.TclError:
            pass

    @classmethod
    def _restack(cls):
        bottom = None
        for t in reversed(cls.stack):  # newest at the bottom
            t.update_idletasks()
            w, h = max(t.winfo_reqwidth(), 300), t.winfo_reqheight()
            if bottom is None:
                bottom = t.winfo_screenheight() - 64
            bottom -= h
            t.geometry(f"{w}x{h}+{t.winfo_screenwidth() - w - 24}+{bottom}")
            bottom -= 10

    def close(self):
        if self in Toast.stack:
            Toast.stack.remove(self)
            self.destroy()
            Toast._restack()


class DownloadsPanel(ttk.Frame):
    """The Downloads tab: release files and Actions build artifacts for the current project."""

    def __init__(self, parent, app):
        super().__init__(parent, padding=(0, 8, 0, 0))
        self.app = app
        self.items = {}         # tree row -> ("release" | "asset" | "artifact", GitHub data)
        self.loaded_for = None  # project path the tree is showing
        self.gh = None

        self.banner = tk.Frame(self, bg="#fff8c5", padx=10, pady=6, highlightthickness=1,
                               highlightbackground="#d4a72c")
        self.banner_text = tk.Label(self.banner, bg="#fff8c5", fg="#3b2300", justify="left", anchor="w")
        self.banner_text.pack(side="left", fill="x", expand=True)
        self.banner_btn = ttk.Button(self.banner, text="View on GitHub")
        self.banner_btn.pack(side="right", padx=(8, 0))

        self.bar = ttk.Frame(self)
        self.bar.pack(fill="x", pady=(0, 6))
        ttk.Button(self.bar, text="⬇ Download", command=self.download_selected).pack(side="left")
        ttk.Button(self.bar, text="↻ Refresh", command=self.load).pack(side="left", padx=6)
        ttk.Button(self.bar, text="Actions page", command=lambda: self._open_web("actions")).pack(side="right")
        ttk.Button(self.bar, text="Releases page", command=lambda: self._open_web("releases")).pack(side="right", padx=6)

        tf = ttk.Frame(self)
        tf.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(tf, columns=("info", "date"), show="tree headings", selectmode="browse")
        for col, text, w, st in [("#0", "Release / file", 380, True), ("info", "Size / status", 160, False),
                                 ("date", "Date", 100, False)]:
            self.tree.heading(col, text=text, anchor="w")
            self.tree.column(col, width=w, stretch=st, anchor="w")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self.download_selected(quiet=True))
        self.msg = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.msg, foreground="gray").pack(anchor="w", pady=(4, 0))

    def _open_web(self, page):
        if self.gh:
            webbrowser.open(f"https://github.com/{self.gh[0]}/{self.gh[1]}/{page}")

    def load(self):
        p = self.app.current
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        self.loaded_for = p["path"] if p else None
        self.gh = parse_github(origin_url(p["path"])) if p and Path(p["path"]).is_dir() else None
        if not p:
            self.msg.set("Select a project.")
            return
        if not self.gh:
            self.msg.set("This project has no GitHub remote named 'origin'.")
            return
        self.msg.set("Loading from GitHub…")
        project, (owner, repo) = dict(p), self.gh

        def work():
            token = try_github_token()
            try:
                base = f"/repos/{owner}/{repo}"
                rels = github_api("GET", f"{base}/releases?per_page=15", token, timeout=15)
                runs = github_api("GET", f"{base}/actions/runs?per_page=30", token, timeout=15).get("workflow_runs", [])
                arts = github_api("GET", f"{base}/actions/artifacts?per_page=30", token, timeout=15).get("artifacts", [])
                res = (rels, runs, arts, None)
            except RuntimeError as e:
                res = ([], [], [], str(e) + ("" if token else " — log in with 🔑 GitHub login for private repos"))
            self.app.q.put(("call", lambda: self._render(project, *res)))
        threading.Thread(target=work, daemon=True).start()

    def _render(self, project, rels, runs, arts, err):
        if project["path"] != self.loaded_for:
            return  # the user switched project while this was loading
        if err:
            self.msg.set(err)
            return
        runs_by_id = {r["id"]: r for r in runs}
        for i, rel in enumerate(rels):
            kind = "draft" if rel.get("draft") else "pre-release" if rel.get("prerelease") else "release"
            title = rel.get("name") or rel["tag_name"]
            assets = rel.get("assets", [])
            pid = self.tree.insert("", "end", open=(i == 0),
                                   text=rel["tag_name"] + (f" — {title}" if title != rel["tag_name"] else ""),
                                   values=(f"{kind} · {len(assets)} file{'s' if len(assets) != 1 else ''}",
                                           (rel.get("published_at") or rel.get("created_at") or "")[:10]))
            self.items[pid] = ("release", rel)
            for a in assets:
                iid = self.tree.insert(pid, "end", text="📦 " + a["name"],
                                       values=(human_size(a.get("size")), (a.get("updated_at") or "")[:10]))
                self.items[iid] = ("asset", a)
            if not assets:
                self.tree.insert(pid, "end", text="(no files yet)", values=("", ""))
        live = [a for a in arts if not a.get("expired")]
        if live:
            pid = self.tree.insert("", "end", text="Build artifacts from Actions (manual runs)", open=not rels,
                                   values=(f"{len(live)} file{'s' if len(live) != 1 else ''}", ""))
            for a in live:
                wr = a.get("workflow_run") or {}
                run = runs_by_id.get(wr.get("id"))
                where = f"run #{run['run_number']} · {run.get('head_branch', '')}" if run else wr.get("head_branch", "")
                iid = self.tree.insert(pid, "end", text=f"🗜 {a['name']}.zip   ({where})",
                                       values=(human_size(a.get("size_in_bytes")), (a.get("created_at") or "")[:10]))
                self.items[iid] = ("artifact", a)
        self.msg.set(f"{len(rels)} release(s), {len(live)} build artifact(s). Double-click a file to download it."
                     if rels or live else "No releases or build artifacts yet.")
        self.app.apply_runs(project, runs)  # keeps the 'building' banner in sync with what's shown

    def set_builds(self, runs):
        if not runs:
            self.banner.pack_forget()
            return
        n = len(runs)
        lines = [f"⏳ {n} build{'s' if n != 1 else ''} running — the files will show up here when finished."]
        for r in runs[:4]:
            started = time_ago(r.get("run_started_at") or r.get("created_at"))
            lines.append(f"     • {r.get('name') or 'Workflow'} · {r.get('display_title') or r.get('head_branch', '')}"
                         f" · {r.get('status', '').replace('_', ' ')}" + (f" · started {started}" if started else ""))
        self.banner_text.config(text="\n".join(lines))
        url = runs[0].get("html_url")
        self.banner_btn.config(command=lambda: url and webbrowser.open(url))
        self.banner.pack(fill="x", pady=(0, 8), before=self.bar)

    def download_selected(self, quiet=False):
        sel = self.tree.selection()
        kind, data = self.items.get(sel[0], (None, None)) if sel else (None, None)
        if kind not in ("asset", "artifact"):
            if not quiet:
                messagebox.showinfo(APP_NAME, "Select a file inside a release (or a build artifact) to download.",
                                    parent=self.app)
            return
        iid, token = sel[0], try_github_token()
        if kind == "artifact" and not token:
            messagebox.showerror(APP_NAME, "Downloading build artifacts needs your GitHub login.\n"
                                 "Use 🔑 GitHub login… first.", parent=self.app)
            return
        start = self.app.config_data.get("download_dir") or str(Path.home() / "Downloads")
        folder = filedialog.askdirectory(parent=self.app, title="Save the download in…",
                                         initialdir=start if Path(start).is_dir() else str(Path.home()))
        if not folder:
            return
        self.app.config_data["download_dir"] = folder
        self.app.save_config()
        if kind == "asset":
            url, accept, name = data["url"], "application/octet-stream", data["name"]
        else:
            url, accept, name = data["archive_download_url"], "application/vnd.github+json", data["name"] + ".zip"
        dest = os.path.join(folder, name)
        if os.path.exists(dest) and not messagebox.askyesno(APP_NAME, f"{name} already exists in that folder.\n"
                                                             "Replace it?", parent=self.app):
            return
        last = [-1]

        def set_info(text):
            if self.tree.exists(iid):
                self.tree.set(iid, "info", text)

        def progress(done, total):
            pct = done * 100 // total if total else done // (1024 * 1024)
            if pct != last[0]:
                last[0] = pct
                text = f"⬇ {pct}%" if total else f"⬇ {human_size(done)}"
                self.app.q.put(("call", lambda: set_info(text)))

        def work():
            try:
                github_download(url, token, dest, accept, progress)
                err = None
            except Exception as e:
                err = str(e)

            def finished():
                set_info("✖ failed" if err else "✔ downloaded")
                if err:
                    Toast(self.app, "Download failed", f"{name}\n{err}", "err")
                else:
                    Toast(self.app, "Download complete", f"{name}\nSaved in {folder}", "ok",
                          action=("Open folder", lambda: open_path(folder)))
            self.app.q.put(("call", finished))
        set_info("⬇ starting…")
        threading.Thread(target=work, daemon=True).start()


# --------------------------------------------------------------------------- main window

class App(tk.Tk):
    def __init__(self):
        # className sets the Linux WM_CLASS ("Git-project-manager") so the .desktop entry matches the window
        super().__init__(className="git-project-manager")
        self.title(APP_NAME)
        self.geometry("1120x720")
        self.minsize(860, 540)
        self.config_data = self.load_config()
        self.q = queue.Queue()
        self.log_lock = threading.Lock()
        self.busy = False
        self.current = None
        self.forcing = False   # True only while a forced command's steps are being built
        self.builds = {}       # project path -> GitHub Actions runs that are still running
        self._seen_builds = set()
        self._run_toasts = {}  # run id -> its "build running" notification
        self._watch_running = False
        self._watch_cycle = 0
        self.dl_unseen = False
        self.watch_var = tk.BooleanVar(value=self.config_data.get("watch_builds", True))
        self.force_var = tk.BooleanVar(value=False)
        self.check_on_launch_var = tk.BooleanVar(value=bool(self.config_data.get("check_on_launch")))

        self._setup_style()
        self._set_icon()
        self._build_menu()
        self._build_ui()
        self.refresh_project_list()

        last = self.config_data.get("last")
        proj = next((p for p in self.config_data["projects"] if p["path"] == last), None)
        if proj or self.config_data["projects"]:
            self.select_project(proj or self.config_data["projects"][0])
        else:
            self.render_buttons()

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(80, self._poll)
        self.after(2500, self._watch_tick)
        if not shutil.which("git"):
            messagebox.showerror(APP_NAME, "Git was not found on your PATH.\nInstall it from https://git-scm.com and restart.")
        elif self.check_on_launch_var.get():
            self.after(400, self.check_all_status)

    # ---------- config
    def load_config(self):
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except Exception:
            messagebox.showwarning(APP_NAME, f"Could not read {CONFIG_FILE}; starting with an empty project list.")
            data = {}
        data.setdefault("projects", [])
        for p in data["projects"]:
            p["buttons"] = normalize_buttons(p.get("buttons"))
        return data

    def save_config(self):
        APP_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.config_data, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)

    # ---------- layout
    def _setup_style(self):
        style = ttk.Style(self)
        if sys.platform.startswith("linux"):
            style.theme_use("clam")
        base = tkfont.nametofont("TkDefaultFont")
        self.title_font = base.copy()
        self.title_font.configure(size=base.cget("size") + 6, weight="bold")
        self.head_font = base.copy()
        self.head_font.configure(size=base.cget("size") + 2, weight="bold")
        style.configure("Title.TLabel", font=self.title_font)
        style.configure("Heading.TLabel", font=self.head_font)
        style.configure("Cmd.TButton", padding=(8, 6))

    def _set_icon(self):
        """Use icon.png as the window/taskbar icon (next to the script, or bundled in a built binary)."""
        path = resource_path("icon.png")
        if os.path.isfile(path):
            try:
                self._icon = tk.PhotoImage(file=path)
                self.iconphoto(True, self._icon)
            except tk.TclError:
                pass

    def _build_menu(self):
        m = tk.Menu(self)
        fm = tk.Menu(m, tearoff=False)
        fm.add_command(label="New project…", command=self.new_project_dialog)
        fm.add_command(label="Import existing folder…", command=self.import_dialog)
        fm.add_command(label="Clone from URL…", command=lambda: self.run_command("clone", None))
        fm.add_separator()
        fm.add_command(label="Quit", command=self.on_close)
        m.add_cascade(label="File", menu=fm)
        gm = tk.Menu(m, tearoff=False)
        gm.add_command(label="GitHub login…", command=self.login_dialog)
        gm.add_command(label="Test GitHub login", command=self.test_login)
        gm.add_separator()
        gm.add_checkbutton(label="Watch GitHub builds (notify when done)", variable=self.watch_var,
                           command=self._toggle_watch)
        gm.add_separator()
        gm.add_command(label="Check all status", command=self.check_all_status)
        gm.add_checkbutton(label="Check all status at launch", variable=self.check_on_launch_var,
                           command=self._toggle_launch_check)
        gm.add_separator()
        gm.add_command(label="Clean up artifacts on all projects…",
                       command=lambda: self.cleanup_artifacts(self.config_data["projects"]))
        gm.add_command(label="Check Actions storage", command=self.check_actions_storage)
        gm.add_separator()
        gm.add_command(label="Command log…", command=lambda: LogViewer(self))
        m.add_cascade(label="Git", menu=gm)
        pm = tk.Menu(m, tearoff=False)
        pm.add_command(label="Settings…", command=self.open_settings)
        pm.add_command(label="Open folder", command=self.open_folder)
        pm.add_command(label="Open on GitHub", command=lambda: self.run_command("open_web"))
        pm.add_command(label="Refresh", command=self.refresh_header)
        m.add_cascade(label="Project", menu=pm)
        self.config(menu=m)

    def _build_ui(self):
        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(self, textvariable=self.status_var, anchor="w", padding=(10, 3), relief="sunken").pack(side="bottom", fill="x")

        paned = ttk.PanedWindow(self, orient="horizontal")
        paned.pack(fill="both", expand=True)
        left = ttk.Frame(paned, padding=10)
        right = ttk.Frame(paned, padding=10)
        paned.add(left, weight=1)
        paned.add(right, weight=4)

        # left: projects
        ttk.Label(left, text="Projects", style="Heading.TLabel").pack(anchor="w")
        lf = ttk.Frame(left)
        lf.pack(fill="both", expand=True, pady=8)
        self.proj_list = tk.Listbox(lf, activestyle="none", exportselection=False, width=26)
        psb = ttk.Scrollbar(lf, orient="vertical", command=self.proj_list.yview)
        self.proj_list.configure(yscrollcommand=psb.set)
        self.proj_list.pack(side="left", fill="both", expand=True)
        psb.pack(side="right", fill="y")
        self.proj_list.bind("<<ListboxSelect>>", self._on_list_select)
        ttk.Button(left, text="＋  New project…", command=self.new_project_dialog).pack(fill="x", pady=2)
        ttk.Button(left, text="⇪  Import existing…", command=self.import_dialog).pack(fill="x", pady=2)
        ttk.Button(left, text="⤓  Clone from URL…", command=lambda: self.run_command("clone", None)).pack(fill="x", pady=2)
        ttk.Button(left, text="🔑  GitHub login…", command=self.login_dialog).pack(fill="x", pady=(12, 2))

        # right: header
        header = ttk.Frame(right)
        header.pack(fill="x")
        self.title_lbl = ttk.Label(header, text="No project selected", style="Title.TLabel")
        self.title_lbl.pack(side="left")
        ttk.Button(header, text="⚙ Settings", command=self.open_settings).pack(side="right")
        ttk.Button(header, text="📂 Open folder", command=self.open_folder).pack(side="right", padx=6)
        ttk.Button(header, text="↻ Refresh", command=self.refresh_header).pack(side="right")
        self.info_var = tk.StringVar()
        ttk.Label(right, textvariable=self.info_var, foreground="gray", justify="left").pack(anchor="w", pady=(4, 8))

        ch = ttk.Frame(right)
        ch.pack(fill="x", pady=(0, 4))
        ttk.Label(ch, text="Commands", style="Heading.TLabel").pack(side="left")
        fc = ttk.Checkbutton(ch, text="⚠ Force", variable=self.force_var, command=self.render_buttons)
        fc.pack(side="right")
        fc.bind("<Enter>", lambda e: self.status_var.set(
            "Force mode: the next forceable command runs with force after a warning. Turns off after one use."))
        fc.bind("<Leave>", lambda e: self.status_var.set("Running…" if self.busy else "Ready."))
        self.cmd_frame = ttk.LabelFrame(right, padding=8)
        self.cmd_frame.pack(fill="x")

        self.tabs = ttk.Notebook(right)
        self.tabs.pack(fill="both", expand=True, pady=(12, 0))
        out_tab = ttk.Frame(self.tabs, padding=(0, 6, 0, 0))
        self.downloads = DownloadsPanel(self.tabs, self)
        self.tabs.add(out_tab, text="Output")
        self.tabs.add(self.downloads, text="Downloads")
        self.tabs.bind("<<NotebookTabChanged>>", self._tab_changed)
        oh = ttk.Frame(out_tab)
        oh.pack(fill="x", pady=(0, 4))
        ttk.Button(oh, text="Clear", command=self.clear_console).pack(side="right")
        cf = ttk.Frame(out_tab)
        cf.pack(fill="both", expand=True)
        self.console = tk.Text(cf, wrap="word", state="disabled", bg="#1e1f22", fg="#dcdcdc",
                               insertbackground="#dcdcdc", font=tkfont.nametofont("TkFixedFont"),
                               padx=8, pady=6, relief="flat")
        csb = ttk.Scrollbar(cf, orient="vertical", command=self.console.yview)
        self.console.configure(yscrollcommand=csb.set)
        self.console.pack(side="left", fill="both", expand=True)
        csb.pack(side="right", fill="y")
        self.console.tag_configure("cmd", foreground="#6cb6ff")
        self.console.tag_configure("proj", foreground="#e5c07b")
        self.console.tag_configure("ok", foreground="#7ec699")
        self.console.tag_configure("err", foreground="#ff7b72")

    # ---------- project list
    def refresh_project_list(self):
        self.proj_list.delete(0, "end")
        for p in self.config_data["projects"]:
            missing = not Path(p["path"]).is_dir()
            mark = "  ⚠" if missing else "  ⏳" if p["path"] in self.builds else ""
            self.proj_list.insert("end", p["name"] + mark)
        if self.current in self.config_data["projects"]:
            i = self.config_data["projects"].index(self.current)
            self.proj_list.selection_clear(0, "end")
            self.proj_list.selection_set(i)

    def _on_list_select(self, _=None):
        s = self.proj_list.curselection()
        if s:
            self.select_project(self.config_data["projects"][s[0]])

    def select_project(self, p):
        self.current = p
        if p in self.config_data["projects"]:
            i = self.config_data["projects"].index(p)
            self.proj_list.selection_clear(0, "end")
            self.proj_list.selection_set(i)
            self.proj_list.see(i)
            self.config_data["last"] = p["path"]
            self.save_config()
        self.render_buttons()
        self.refresh_header()
        self.dl_unseen = False
        if self._downloads_visible():
            self.downloads.load()
        self._update_build_indicators()

    # ---------- Downloads tab + GitHub build watcher
    def _downloads_visible(self):
        return self.tabs.select() == str(self.downloads)

    def _tab_changed(self, _=None):
        if self._downloads_visible():
            self.dl_unseen = False
            cur = self.current["path"] if self.current else None
            if self.downloads.loaded_for != cur or not self.downloads.items:
                self.downloads.load()
            self._update_build_indicators()

    def show_downloads(self, path):
        p = next((x for x in self.config_data["projects"] if x["path"] == path), None)
        if p and p is not self.current:
            self.select_project(p)
        self.tabs.select(self.downloads)
        self.downloads.load()
        self.deiconify()
        self.lift()

    def _update_build_indicators(self):
        cur = self.current["path"] if self.current else None
        running = self.builds.get(cur, [])
        text = "Downloads" + (f"  ⏳ {len(running)} building" if running else "") + ("  ●" if self.dl_unseen else "")
        self.tabs.tab(self.downloads, text=text)
        self.downloads.set_builds(running)
        self.refresh_project_list()

    def _toggle_watch(self):
        self.config_data["watch_builds"] = bool(self.watch_var.get())
        self.save_config()
        if not self.watch_var.get():
            self.builds.clear()
            self._update_build_indicators()

    def _watch_tick(self):
        """Every 20 s: check the current project and any project that is building; every 60 s: all projects."""
        self.after(20000, self._watch_tick)
        self._watch_cycle += 1
        self.check_builds(full=self._watch_cycle % 3 == 1)

    def check_builds(self, full=False, only=None):
        if not self.watch_var.get() or self._watch_running:
            return
        cur = self.current["path"] if self.current else None
        targets = [dict(p) for p in self.config_data["projects"]
                   if (only is not None and p["path"] in only)
                   or (only is None and (full or p["path"] == cur or p["path"] in self.builds))]
        if not targets:
            return
        self._watch_running = True

        def work():
            results = []
            try:
                token = try_github_token()
                for p in targets:
                    # Without a login GitHub allows only 60 requests an hour, so just watch the current project.
                    if not token and (p["path"] != cur or not full):
                        continue
                    if not Path(p["path"]).is_dir():
                        continue
                    gh = parse_github(origin_url(p["path"]))
                    if not gh:
                        continue
                    try:
                        data = github_api("GET", f"/repos/{gh[0]}/{gh[1]}/actions/runs?per_page=20", token, timeout=15)
                        results.append((p, data.get("workflow_runs", [])))
                    except RuntimeError:
                        pass
            finally:
                def apply():
                    self._watch_running = False
                    for p, runs in results:
                        self.apply_runs(p, runs)
                self.q.put(("call", apply))
        threading.Thread(target=work, daemon=True).start()

    def apply_runs(self, project, runs):
        """Compare with what was running before and notify about builds that started or finished."""
        path, name = project["path"], project["name"]
        first_look = path not in self._seen_builds
        self._seen_builds.add(path)
        active = [r for r in runs if r.get("status") in ACTIVE_RUN_STATES]
        before = {r["id"]: r for r in self.builds.get(path, [])}
        now_ids = {r["id"] for r in active}
        by_id = {r["id"]: r for r in runs}
        for r in active:
            if r["id"] not in before:
                what = f"{r.get('name') or 'Workflow'} · {r.get('display_title') or r.get('head_branch', '')}"
                self._run_toasts[r["id"]] = Toast(
                    self, f"{'Build running' if first_look else 'Build started'} — {name}", what, "busy",
                    action=("View", lambda u=r.get("html_url"): u and webbrowser.open(u)), timeout=30000)
        finished_ok = False
        for rid, old in before.items():
            if rid in now_ids:
                continue
            if rid in self._run_toasts:  # replace its "running" notification
                self._run_toasts.pop(rid).close()
            r = by_id.get(rid, old)
            what = f"{r.get('name') or 'Workflow'} · {r.get('display_title') or r.get('head_branch', '')}"
            concl = r.get("conclusion")
            if concl in ("failure", "cancelled", "timed_out", "startup_failure", "action_required"):
                Toast(self, f"Build {concl.replace('_', ' ')} — {name}", what, "err",
                      action=("View", lambda u=r.get("html_url"): u and webbrowser.open(u)))
            else:
                finished_ok = True
                Toast(self, f"Build finished — {name}", f"{what}\nThe files are ready in Downloads.", "ok",
                      action=("Show downloads", lambda p=path: self.show_downloads(p)))
        if active:
            self.builds[path] = active
        else:
            self.builds.pop(path, None)
        if finished_ok and self.current and self.current["path"] == path:
            if self._downloads_visible():
                self.after(3000, self.downloads.load)  # give GitHub a moment to list the new files
            else:
                self.dl_unseen = True
        self._update_build_indicators()

    def add_project(self, path, name=None):
        path = str(Path(path).expanduser().resolve())
        for p in self.config_data["projects"]:
            if os.path.normcase(p["path"]) == os.path.normcase(path):
                self.select_project(p)
                return p
        p = {"name": name or Path(path).name, "path": path,
             "buttons": normalize_buttons(self.config_data.get("default_buttons"))}
        self.config_data["projects"].append(p)
        self.config_data["projects"].sort(key=lambda x: x["name"].lower())
        self.save_config()
        self.refresh_project_list()
        self.select_project(p)
        return p

    def remove_project(self, p):
        self.config_data["projects"].remove(p)
        self.current = None
        self.save_config()
        self.refresh_project_list()
        if self.config_data["projects"]:
            self.select_project(self.config_data["projects"][0])
        else:
            self.render_buttons()
            self.refresh_header()

    def refresh_header(self):
        p = self.current
        if not p:
            self.title_lbl.config(text="No project selected")
            self.info_var.set("Create, import or clone a project to get started.")
            return
        self.title_lbl.config(text=p["name"])
        path = p["path"]
        if not Path(path).is_dir():
            self.info_var.set(f"⚠ Folder not found: {path}")
        elif git_out(["rev-parse", "--git-dir"], path)[0] != 0:
            self.info_var.set(f"{path}\nNot a git repository yet — use Init.")
        else:
            branch = current_branch(path) or "(detached)"
            remote = origin_url(path) or "none"
            _, changes = git_out(["status", "--porcelain"], path)
            n = len(changes.splitlines()) if changes else 0
            self.info_var.set(f"{path}\nBranch: {branch}   ·   Remote: {remote}   ·   "
                              f"{n} uncommitted change{'s' if n != 1 else ''}")

    def render_buttons(self):
        for w in self.cmd_frame.winfo_children():
            w.destroy()
        p = self.current
        if not p:
            ttk.Label(self.cmd_frame, text="Select or add a project on the left.").grid(row=0, column=0, sticky="w")
            return
        visible = [k for k, v in p["buttons"] if v]
        if not visible:
            ttk.Label(self.cmd_frame, text="All buttons are hidden — open ⚙ Settings to show some.").grid(row=0, column=0, sticky="w")
            return
        cols = 4
        forcing = self.force_var.get()
        for c in range(cols):
            self.cmd_frame.columnconfigure(c, weight=1, uniform="cmd")
        for i, key in enumerate(visible):
            cmd = COMMANDS[key]
            can_force = "force" in cmd
            b = ttk.Button(self.cmd_frame, text=("⚠ " if forcing and can_force else "") + cmd["label"],
                           style="Cmd.TButton", command=lambda k=key: self.run_command(k))
            if forcing and not can_force:
                b.state(["disabled"])
            b.grid(row=i // cols, column=i % cols, sticky="ew", padx=3, pady=3)
            desc = cmd["force"][0] if forcing and can_force else cmd["desc"]
            b.bind("<Enter>", lambda e, d=desc: self.status_var.set(d))
            b.bind("<Leave>", lambda e: self.status_var.set("Running…" if self.busy else "Ready."))

    # ---------- running commands
    def ask(self, title, fields, intro=None, **kw):
        return FormDialog(self, title, fields, intro=intro, **kw).result

    def run_command(self, key, p="current"):
        if p == "current":
            p = self.current
        cmd = COMMANDS[key]
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait for the current command to finish.")
            return
        if cmd.get("needs_project", True):
            if not p:
                messagebox.showinfo(APP_NAME, "Select a project first.")
                return
            if not Path(p["path"]).is_dir():
                messagebox.showerror(APP_NAME, f"The folder no longer exists:\n{p['path']}")
                return
            if cmd.get("needs_repo", True) and git_out(["rev-parse", "--git-dir"], p["path"])[0] != 0:
                if messagebox.askyesno(APP_NAME, f"'{p['name']}' is not a git repository yet.\nRun git init now?"):
                    self.run_steps(p, b_init(self, p), lambda ok: self.refresh_header())
                return
        force = bool(self.force_var.get() and cmd.get("force"))
        if force:
            where = f"\n\nProject: {p['name']}" if p else ""
            if not messagebox.askyesno(f"Force {cmd['label']}?",
                                       f"{cmd['force'][1]}{where}\n\nThis cannot be undone. Continue?",
                                       icon="warning", default="no"):
                return
        self.forcing = force
        try:
            result = cmd["build"](self, p)
        finally:
            self.forcing = False
        if not result:
            return
        if force:  # force mode is one-shot, so the next click is never forced by accident
            self.force_var.set(False)
            self.render_buttons()
        steps, on_done = result if isinstance(result, tuple) else (result, None)

        def finished(ok):
            self.refresh_header()
            if on_done:
                on_done(ok)
            if ok and p and key in ("tag", "release", "push"):  # a push may start a build — look soon
                self.after(10000, lambda path=p["path"]: self.check_builds(only=[path]))
        self.run_steps(p, steps, finished)

    def run_steps(self, project, steps, on_done=None, stop_on_error=True):
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait for the current command to finish.")
            return
        self.busy = True
        self.status_var.set("Running…")
        self.tabs.select(0)  # show the Output tab while commands run
        threading.Thread(target=self._worker, args=(project, steps, on_done, stop_on_error), daemon=True).start()

    def _worker(self, project, steps, on_done, stop_on_error=True):
        ok = True
        for step in steps:
            proj = step.get("project") or project
            pname = proj["name"] if proj else "(global)"
            cwd = step["cwd"] or (proj["path"] if proj else str(Path.home()))
            label = step["label"] or quote_cmd(step["argv"])
            self.q.put(("text", (f"\n{pname} ", "proj")))
            self.q.put(("text", (f"$ {label}\n", "cmd")))
            t0 = time.time()
            if step["func"]:
                try:
                    out, code = (step["func"]() or ""), 0
                except Exception as e:
                    out, code = f"{e}", 1
                if out:
                    out = out if out.endswith("\n") else out + "\n"
                    self.q.put(("text", (out, None if code == 0 else "err")))
            else:
                code, out = self._stream(step["argv"], cwd, step["stdin"])
            dur = time.time() - t0
            self.q.put(("text", (f"[{'✔' if code == 0 else '✖'} exit {code} · {dur:.1f}s]\n", "ok" if code == 0 else "err")))
            if code != 0 and re.search(r"could not read Username|terminal prompts disabled|Authentication failed", out):
                self.q.put(("text", ("Git needs your GitHub login. Use 🔑 GitHub login… and try again.\n", "err")))
            self.write_log(pname, cwd, label, code, dur, out)
            if code != 0:
                ok = False
                if stop_on_error:
                    break
        self.q.put(("done", (ok, on_done)))

    def _stream(self, argv, cwd, stdin):
        if not os.path.isdir(cwd):
            msg = f"Folder does not exist: {cwd}\n"
            self.q.put(("text", (msg, "err")))
            return 1, msg
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", env=git_env(), creationflags=NO_WINDOW, bufsize=1,
            )
        except FileNotFoundError:
            msg = f"Command not found: {argv[0]}\n"
            self.q.put(("text", (msg, "err")))
            return 127, msg
        except Exception as e:
            msg = f"{e}\n"
            self.q.put(("text", (msg, "err")))
            return 1, msg
        if stdin is not None:
            try:
                proc.stdin.write(stdin)
                proc.stdin.close()
            except OSError:
                pass
        chunks = []
        for line in proc.stdout:
            chunks.append(line)
            self.q.put(("text", (line, None)))
        proc.wait()
        return proc.returncode, "".join(chunks)

    def write_log(self, project, cwd, command, code, dur, output):
        entry = {"time": datetime.datetime.now().isoformat(timespec="seconds"), "project": project,
                 "cwd": cwd, "command": command, "exit_code": code, "duration": round(dur, 2),
                 "output": output[-MAX_LOGGED_OUTPUT:]}
        with self.log_lock:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "text":
                    self.console_write(*payload)
                elif kind == "call":  # background threads hand UI updates to the main thread
                    try:
                        payload()
                    except Exception as e:
                        self.console_write(f"{e}\n", "err")
                elif kind == "done":
                    ok, cb = payload
                    self.busy = False
                    self.status_var.set("Done." if ok else "Finished with errors — see output.")
                    if cb:
                        try:
                            cb(ok)
                        except Exception as e:
                            self.console_write(f"{e}\n", "err")
        except queue.Empty:
            pass
        finally:
            self.after(80, self._poll)

    def console_write(self, text, tag=None):
        self.console.configure(state="normal")
        self.console.insert("end", text, tag or ())
        if int(self.console.index("end-1c").split(".")[0]) > 6000:
            self.console.delete("1.0", "1000.0")
        self.console.see("end")
        self.console.configure(state="disabled")

    def clear_console(self):
        self.console.configure(state="normal")
        self.console.delete("1.0", "end")
        self.console.configure(state="disabled")

    # ---------- dialogs
    def open_settings(self):
        if self.current:
            SettingsDialog(self, self.current)
        else:
            messagebox.showinfo(APP_NAME, "Select a project first.")

    def open_folder(self):
        if self.current and Path(self.current["path"]).is_dir():
            open_path(self.current["path"])

    def import_dialog(self):
        folder = filedialog.askdirectory(title="Choose an existing project folder",
                                         initialdir=self.config_data.get("default_parent", str(Path.home())))
        if not folder:
            return
        is_repo = git_out(["rev-parse", "--git-dir"], folder)[0] == 0
        p = self.add_project(folder)
        if not is_repo and messagebox.askyesno(APP_NAME, "This folder is not a git repository yet.\nRun git init now?"):
            self.run_steps(p, b_init(self, p), lambda ok: self.refresh_header())

    def new_project_dialog(self):
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait for the current command to finish.")
            return
        default_parent = self.config_data.get("default_parent") or str(
            Path.home() / "Projects" if (Path.home() / "Projects").is_dir() else Path.home())
        r = self.ask("New project", [
            F("name", "Project name", hint="Used for the folder and GitHub repository name."),
            F("parent", "Create inside", default_parent, "folder"),
            F("description", "Description"),
            F("gitignore", ".gitignore", "Python", "combo", values=list(GITIGNORES)),
            F("readme", "Create a README.md", True, "check"),
            F("github", "Create a matching GitHub repository and push to it", True, "check"),
            F("private", "Make the GitHub repository private", True, "check"),
        ], intro="Creates a new folder with a git repository and a first commit, "
                 "and (optionally) a repository on GitHub. The GitHub part needs 🔑 GitHub login first.",
            ok_text="Create")
        if not r:
            return
        slug = slugify(r["name"])
        if not slug:
            messagebox.showerror(APP_NAME, "Please enter a project name.")
            return
        dest = Path(r["parent"]).expanduser() / slug
        if dest.exists() and any(dest.iterdir()):
            messagebox.showerror(APP_NAME, f"{dest} already exists and is not empty.\nUse Import instead.")
            return
        cwd = str(dest)

        def scaffold():
            dest.mkdir(parents=True, exist_ok=True)
            if r["readme"]:
                (dest / "README.md").write_text(f"# {r['name']}\n\n{r['description']}\n", encoding="utf-8")
            gi = GITIGNORES.get(r["gitignore"], "")
            if gi:
                (dest / ".gitignore").write_text(gi, encoding="utf-8")
            return f"Created {dest}"

        steps = [S(func=scaffold, label=f"create folder {dest}"),
                 S(["git", "init", "-b", "main"], cwd=cwd),
                 S(["git", "add", "-A"], cwd=cwd),
                 S(["git", "commit", "--allow-empty", "-m", "Initial commit"], cwd=cwd)]
        if r["github"]:
            def create_remote():
                data = github_api("POST", "/user/repos", get_github_token(),
                                  {"name": slug, "description": r["description"], "private": r["private"]})
                url = data["clone_url"]
                code, out = git_out(["remote", "add", "origin", url], cwd)
                if code != 0:
                    raise RuntimeError(out)
                return f"Created {data.get('html_url')}\nAdded remote origin → {url}"
            steps += [S(func=create_remote, label=f"GitHub API: create repository '{slug}'"),
                      S(["git", "push", "-u", "origin", "main"], cwd=cwd)]

        self.config_data["default_parent"] = r["parent"]
        self.save_config()

        def done(ok):
            if (dest / ".git").exists():
                self.add_project(dest, name=r["name"])
        self.run_steps({"name": r["name"], "path": cwd}, steps, done)

    def login_dialog(self):
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait for the current command to finish.")
            return
        home = str(Path.home())
        _, name = git_out(["config", "--global", "user.name"], home)
        _, email = git_out(["config", "--global", "user.email"], home)
        c, helper = git_out(["config", "--global", "credential.helper"], home)
        options = credential_helper_options()
        fields = [
            F("name", "Your name", name if name and "\n" not in name else "", hint="Shown as the author of your commits."),
            F("email", "Your email", email if email and "\n" not in email else ""),
            F("user", "GitHub username", self.config_data.get("github_user", "")),
            F("token", "Personal access token", kind="password",
              hint="Leave blank to keep the token that is already saved."),
            F("helper", "Store credentials with", helper if c == 0 and helper else options[0], "combo", values=options,
              hint={"store": "'store' saves the token in ~/.git-credentials (plain text, readable only by you).",
                    "manager": "'manager' uses Git Credential Manager (Windows Credential Manager).",
                    "osxkeychain": "'osxkeychain' saves the token in your macOS Keychain."}.get(options[0], "")),
        ]
        if shutil.which("gh"):
            fields.append(F("gh", "Also log in the GitHub CLI (gh) with this token", True, "check"))
        r = self.ask("GitHub login", fields, ok_text="Save",
                     intro="Saves your GitHub login in git's credential helper so push, pull and clone "
                           "never ask for a username or password. GitHub needs a personal access token "
                           "(classic) with the 'repo' and 'workflow' scopes instead of your password.",
                     extra_button=("Create a token on GitHub ↗", lambda: webbrowser.open(TOKEN_URL)))
        if not r:
            return
        steps = []
        for key, cfg in (("name", "user.name"), ("email", "user.email")):
            if r[key]:
                steps.append(S(["git", "config", "--global", cfg, r[key]], cwd=home))
        if r["helper"]:
            steps.append(S(["git", "config", "--global", "credential.helper", r["helper"]], cwd=home))
        if r["user"]:
            self.config_data["github_user"] = r["user"]
            self.save_config()
        if r["token"]:
            if not r["user"]:
                messagebox.showerror(APP_NAME, "Please enter your GitHub username together with the token.")
                return
            steps.append(S(["git", "credential", "approve"], cwd=home,
                           stdin=f"protocol=https\nhost=github.com\nusername={r['user']}\npassword={r['token']}\n\n",
                           label="git credential approve   (saving your GitHub token — hidden)"))
            if r.get("gh"):
                steps.append(S(["gh", "auth", "login", "--with-token"], cwd=home, stdin=r["token"] + "\n",
                               label="gh auth login --with-token   (token hidden)"))
        steps.append(S(func=self._verify_login, label="GitHub API: check login"))
        self.run_steps(None, steps)

    @staticmethod
    def _verify_login():
        data = github_api("GET", "/user", get_github_token())
        return f"✔ GitHub accepted your token — logged in as {data.get('login')}"

    def check_all_status(self):
        """Fetch + status for every project, then a one-line summary per project."""
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait for the current command to finish.")
            return
        repos = [p for p in self.config_data["projects"]
                 if Path(p["path"]).is_dir() and git_out(["rev-parse", "--git-dir"], p["path"])[0] == 0]
        if not repos:
            self.console_write("\nCheck all status: no projects with a git repository yet.\n", "err")
            return
        steps = []
        for p in repos:
            if origin_url(p["path"]):
                steps.append(S(["git", "fetch", "--quiet"], project=p))
            steps.append(S(["git", "status", "-sb"], project=p))
        steps.append(S(func=lambda: status_summary(repos), label="summary of all projects"))
        self.run_steps(None, steps, lambda ok: self.refresh_header(), stop_on_error=False)

    def _github_projects(self, projects):
        """(project, owner, repo) for projects whose folder exists and has a GitHub 'origin'."""
        out = []
        for p in projects:
            if Path(p["path"]).is_dir():
                gh = parse_github(origin_url(p["path"]))
                if gh:
                    out.append((p, gh[0], gh[1]))
        return out

    def cleanup_artifacts(self, projects):
        """Find build artifacts on GitHub, confirm, then delete them (one project or all of them)."""
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait for the current command to finish.")
            return
        targets = self._github_projects(projects)
        if not targets:
            messagebox.showinfo(APP_NAME, "No project with a GitHub remote named 'origin' was found.")
            return
        token = try_github_token()
        if not token:
            messagebox.showerror(APP_NAME, "Deleting build artifacts needs your GitHub login.\n"
                                 "Use 🔑 GitHub login… first.")
            return
        where = targets[0][0]["name"] if len(targets) == 1 else f"all {len(targets)} GitHub projects"
        r = self.ask("Clean up build artifacts", [
            F("mode", "Delete", next(iter(CLEANUP_MODES)), "combo", values=list(CLEANUP_MODES), readonly=True,
              hint="Build artifacts are the files GitHub Actions keeps from each run (the zips in Downloads ▸ "
                   "Build artifacts). Files attached to releases are never touched."),
        ], intro=f"Free up GitHub Actions storage in {where}. You'll see what will be deleted before anything is.",
            ok_text="Find artifacts")
        if not r:
            return
        mode = CLEANUP_MODES.get(r["mode"], "keep_newest")
        found = {}  # project path -> (project, owner, repo, artifacts to delete)

        def scan(p, owner, repo):
            arts = list_live_artifacts(owner, repo, token)
            doomed = artifacts_to_delete(arts, mode)
            found[p["path"]] = (p, owner, repo, doomed)
            size = sum(a.get("size_in_bytes", 0) for a in doomed)
            return (f"{len(arts)} artifact(s), {human_size(sum(a.get('size_in_bytes', 0) for a in arts))} — "
                    f"{len(doomed)} to delete ({human_size(size)})")

        steps = [S(func=lambda t=t: scan(*t), label="GitHub API: list build artifacts", project=t[0]) for t in targets]
        self.run_steps(None, steps, lambda ok: self._confirm_cleanup(found, token), stop_on_error=False)

    def _confirm_cleanup(self, found, token):
        plan = [v for v in found.values() if v[3]]
        if not plan:
            self.console_write("\nNothing to delete — no build artifacts match.\n", "ok")
            return
        count = sum(len(v[3]) for v in plan)
        size = sum(a.get("size_in_bytes", 0) for v in plan for a in v[3])
        lines = "\n".join(f"  • {p['name']}: {len(d)} ({human_size(sum(a.get('size_in_bytes', 0) for a in d))})"
                          for p, _, _, d in plan[:12])
        if len(plan) > 12:
            lines += f"\n  … and {len(plan) - 12} more projects"
        if not messagebox.askyesno("Delete build artifacts?",
                                   f"Delete {count} build artifact{'s' if count != 1 else ''} "
                                   f"({human_size(size)}) from GitHub?\n\n{lines}\n\n"
                                   "This can't be undone. Release files are not affected.",
                                   icon="warning", default="no"):
            self.console_write("\nCleanup cancelled — nothing was deleted.\n", "err")
            return

        def delete(owner, repo, arts):
            freed, failed = 0, []
            for a in arts:
                try:
                    github_api("DELETE", f"/repos/{owner}/{repo}/actions/artifacts/{a['id']}", token, timeout=20)
                    freed += a.get("size_in_bytes", 0)
                except RuntimeError as e:
                    failed.append(f"{a.get('name')}: {e}")
            if failed and len(failed) == len(arts):
                raise RuntimeError("Nothing was deleted.\n" + "\n".join(failed[:5]))
            msg = f"Deleted {len(arts) - len(failed)} artifact(s), freed {human_size(freed)}"
            return msg + (f"\n{len(failed)} could not be deleted:\n" + "\n".join(failed[:5]) if failed else "")

        steps = [S(func=lambda o=o, r=r, d=d: delete(o, r, d), project=p,
                   label=f"GitHub API: delete {len(d)} build artifact(s)") for p, o, r, d in plan]

        def done(ok):
            self.downloads.loaded_for = None  # the Downloads tab reloads next time it's opened
            self.console_write("\nGitHub can take 6–12 hours to show the lower storage on your billing page.\n", "ok")
        self.run_steps(None, steps, done, stop_on_error=False)

    def check_actions_storage(self):
        """Artifact and cache storage for every GitHub project, biggest first."""
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait for the current command to finish.")
            return
        targets = self._github_projects(self.config_data["projects"])
        if not targets:
            messagebox.showinfo(APP_NAME, "No project with a GitHub remote named 'origin' was found.")
            return
        token = try_github_token()
        rows = []

        def measure(p, owner, repo):
            arts = list_live_artifacts(owner, repo, token)
            asize = sum(a.get("size_in_bytes", 0) for a in arts)
            try:
                cache = github_api("GET", f"/repos/{owner}/{repo}/actions/cache/usage", token, timeout=20)
            except RuntimeError:
                cache = {}
            csize = cache.get("active_caches_size_in_bytes", 0) or 0
            ccount = cache.get("active_caches_count", 0) or 0
            rows.append((p["name"], len(arts), asize, ccount, csize))
            return f"artifacts: {len(arts)} · {human_size(asize)}    caches: {ccount} · {human_size(csize)}"

        steps = [S(func=lambda t=t: measure(*t), label="GitHub API: Actions storage", project=t[0]) for t in targets]

        def done(ok):
            if not rows:
                return
            rows.sort(key=lambda r: r[2], reverse=True)
            width = max(len(r[0]) for r in rows) + 2
            out = ["", "Actions storage by project (biggest first)",
                   f"{'Project'.ljust(width)}{'Artifacts':>18}{'Caches':>18}"]
            for name, n, asz, cn, csz in rows:
                out.append(f"{name.ljust(width)}{f'{n} · {human_size(asz)}':>18}{f'{cn} · {human_size(csz)}':>18}")
            total_a, total_c = sum(r[2] for r in rows), sum(r[4] for r in rows)
            out += [f"{'Total'.ljust(width)}{human_size(total_a):>18}{human_size(total_c):>18}",
                    "Artifacts count toward your account's shared Actions/Packages storage; caches have their own "
                    "allowance per repository.",
                    "Account totals: https://github.com/settings/billing", ""]
            self.console_write("\n".join(out), "proj")
            if total_a:
                Toast(self, "Actions storage", f"{human_size(total_a)} in build artifacts across "
                      f"{sum(1 for r in rows if r[2])} project(s).", "info",
                      action=("Clean up…", lambda: self.cleanup_artifacts(self.config_data["projects"])))
        self.run_steps(None, steps, done, stop_on_error=False)

    def _toggle_launch_check(self):
        self.config_data["check_on_launch"] = bool(self.check_on_launch_var.get())
        self.save_config()

    def test_login(self):
        self.run_steps(None, [S(func=self._verify_login, label="GitHub API: check login")])

    def on_close(self):
        if self.busy and not messagebox.askyesno(APP_NAME, "A command is still running. Quit anyway?"):
            return
        self.destroy()


def main():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on high-DPI screens
        except Exception:
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
