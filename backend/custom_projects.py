#!/usr/bin/env python3
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

CONFIG_ROOT = Path.home() / "printer_data" / "config"
MANIFEST = "oc_tunneled_component"
CACHE_SECONDS = 600
APP_DIR = Path(__file__).resolve().parent.parent
IGNORE_PYCACHE = ":(exclude,glob)**/__pycache__/**"
_update_lock = threading.Lock()

_cache = {"time": 0, "projects": None}
_lock = threading.Lock()


def git(path, *args):
    try:
        result = subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True, text=True, timeout=5
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def github_repository(url):
    try:
        parsed = urlparse(url)
        if parsed.hostname not in ("github.com", "www.github.com"):
            return None

        parts = parsed.path.strip("/").removesuffix(".git").split("/")
        if len(parts) != 2 or not all(parts):
            return None

        return parts[0], parts[1]
    except (TypeError, ValueError):
        return None


def github_api(path):
    request = Request(
        "https://api.github.com" + path,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "OpenCreator-Dashboard"
        }
    )
    with urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def check_github(owner, repo, branch, local_commit):
    base = f"/repos/{quote(owner)}/{quote(repo)}"

    try:
        remote = github_api(
            f"{base}/commits/{quote(branch, safe='')}"
        )
        remote_commit = remote["sha"]

        result = {
            "remote_reachable": True,
            "remote_commit": remote_commit,
            "remote_message": remote.get("commit", {}).get(
                "message", ""
            ).splitlines()[0],
            "updates_available": 0,
            "local_ahead": 0,
            "error": None
        }

        if remote_commit == local_commit:
            return result

        comparison = github_api(
            f"{base}/compare/{local_commit}...{remote_commit}"
        )

        result["updates_available"] = comparison.get("ahead_by", 0)
        result["local_ahead"] = comparison.get("behind_by", 0)
        result["comparison_status"] = comparison.get("status")
        return result

    except (HTTPError, URLError, TimeoutError, OSError,
            ValueError, KeyError) as exc:
        return {
            "remote_reachable": False,
            "remote_commit": None,
            "updates_available": None,
            "local_ahead": None,
            "error": str(exc)
        }


def discover_projects():
    projects = []
    ignored = {
        ".git", "__pycache__", ".venv", "venv",
        ".opencreator-updater"
    }

    for current, dirs, files in os.walk(CONFIG_ROOT):
        dirs[:] = [d for d in dirs if d not in ignored]

        if MANIFEST not in files:
            continue

        folder = Path(current)

        try:
            manifest = json.loads(
                (folder / MANIFEST).read_text(encoding="utf-8")
            )

            if manifest.get("schema") != 1:
                continue

            repo_root = git(folder, "rev-parse", "--show-toplevel")
            if not repo_root or Path(repo_root).resolve() != folder.resolve():
                continue

            repository_url = manifest.get("repository", "")
            repository = github_repository(repository_url)

            branch = git(folder, "branch", "--show-current")
            local_commit = git(folder, "rev-parse", "HEAD")
            dirty = bool(git(
                folder, "status", "--porcelain",
                "--untracked-files=normal", "--", ".", IGNORE_PYCACHE
            ))

            item = {
                "id": manifest.get("id"),
                "name": manifest.get("name"),
                "description": manifest.get("description", ""),
                "author": manifest.get("author", ""),
                "repository": repository_url,
                "components": manifest.get("components", []),
                "branch": branch,
                "local_commit": local_commit,
                "dirty": dirty,
                "path": str(folder),
                "remote_reachable": False,
                "remote_commit": None,
                "updates_available": None,
                "local_ahead": None,
                "error": None
            }

            if (
                item["id"] and item["name"]
                and repository and branch and local_commit
            ):
                owner, repo = repository
                item.update(
                    check_github(owner, repo, branch, local_commit)
                )

            projects.append(item)

        except (OSError, ValueError, TypeError):
            continue

    return projects


def collect_custom_projects(force=False):
    now = time.time()

    with _lock:
        if (
            not force
            and _cache["projects"] is not None
            and now - _cache["time"] < CACHE_SECONDS
        ):
            return {"projects": _cache["projects"], "cached": True}

        projects = discover_projects()
        _cache["time"] = now
        _cache["projects"] = projects

        return {"projects": projects, "cached": False}


def run_git(path, *args):
    result = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True,
        timeout=60, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git %s failed" % args[0])
    return result.stdout.strip()


def python_error(path):
    """First syntax error in the Python files of a project, or None."""
    for file in Path(path).rglob("*.py"):
        try:
            compile(file.read_bytes(), str(file), "exec")
        except (SyntaxError, ValueError) as exc:
            return "%s: %s" % (file.name, exc)
    return None


def restart_services(path):
    """Restart the services listed in the manifest ("services": [...]).

    Needs a NOPASSWD sudo rule for each one. Returns those not restarted.
    """
    try:
        manifest = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
        services = list(manifest.get("services", []))
    except (OSError, ValueError, TypeError, AttributeError):
        return []

    failed = []
    for name in services:
        # Klipper is never restarted from here: a print may be running.
        if (not isinstance(name, str) or name == "klipper.service"
                or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service",
                                    name)):
            failed.append(str(name))
            continue
        try:
            done = subprocess.run(
                ["sudo", "-n", "/usr/bin/systemctl", "restart",
                 "--no-block", name],
                capture_output=True, timeout=15
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            done = False
        if not done:
            failed.append(name)
    return failed


def update_project(project_id, force=False):
    """Update one project from GitHub. Force mode discards tracked local changes."""
    if not _update_lock.acquire(blocking=False):
        return {"success": False, "error": "Another update is running"}

    try:
        project = next((p for p in collect_custom_projects()["projects"]
                        if p["id"] == project_id), None)
        if project is None or not project.get("branch"):
            return {"success": False, "error": "Unknown project"}

        path = Path(project["path"])
        run_git(path, "fetch", "origin", project["branch"])

        # Compiled files rewritten by Python must not block the update.
        if run_git(path, "ls-files", "--", "*.pyc"):
            run_git(path, "checkout", "--", "*.pyc")

        if (
            not force
            and run_git(path, "status", "--porcelain", "--untracked-files=no",
                        "--", ".", IGNORE_PYCACHE)
        ):
            return {"success": False,
                    "error": "Local changes present: update refused"}

        old = run_git(path, "rev-parse", "HEAD")
        local_changed = []
        if force:
            local_changed = (
                run_git(path, "diff", "--name-only").splitlines()
                + run_git(path, "diff", "--cached", "--name-only").splitlines()
            )
            run_git(path, "reset", "--hard", "FETCH_HEAD")
        else:
            run_git(path, "merge", "--ff-only", "FETCH_HEAD")

        changed = sorted(set(
            local_changed
            + run_git(path, "diff", "--name-only", old, "HEAD").splitlines()
        ))

        error = python_error(path)
        if error:
            run_git(path, "reset", "--hard" if force else "--keep", old)
            return {"success": False,
                    "error": "Broken update, rolled back. " + error}

        with _lock:
            _cache["projects"] = None

        return {
            "success": True,
            "restart_failed": restart_services(path) if changed else [],
            "restart": bool(changed) and path.resolve() == APP_DIR,
            "install_needed": any(
                name.endswith("install.sh") for name in changed
            ),
        }

    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return {"success": False, "error": str(exc)}

    finally:
        _update_lock.release()
