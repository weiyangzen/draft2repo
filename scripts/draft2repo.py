#!/usr/bin/env python3
"""Publish a local folder to a new GitHub repository over SSH."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any


NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
TRANSIENT_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
TRANSIENT_FILES = {".DS_Store"}
SECRET_NAME_RE = re.compile(
    r"(^|/)(\.env(?:\..+)?|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|.*\.(?:pem|p12|pfx|key))$",
    re.IGNORECASE,
)
GITHUB_MAX_FILE_BYTES = 100 * 1024 * 1024


class Draft2RepoError(RuntimeError):
    pass


def run(
    args: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise Draft2RepoError(f"command failed ({result.returncode}): {' '.join(args)}\n{detail}")
    return result


def require_tool(name: str) -> None:
    if shutil.which(name) is None:
        raise Draft2RepoError(f"required executable not found: {name}")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def validate_name(kind: str, value: str) -> None:
    if not NAME_RE.fullmatch(value) or value in {".", ".."}:
        raise Draft2RepoError(f"invalid {kind}: {value!r}")


def resolve_source(raw: str) -> tuple[Path, os.stat_result]:
    candidate = Path(raw).expanduser()
    if candidate.is_symlink():
        raise Draft2RepoError("source folder must not be a symlink")
    source = candidate.resolve(strict=True)
    if not source.is_dir():
        raise Draft2RepoError(f"source is not a directory: {source}")
    home = Path.home().resolve()
    forbidden = {Path("/"), home, home.parent}
    if source in forbidden or len(source.parts) < 3:
        raise Draft2RepoError(f"refusing unsafe source path: {source}")
    return source, source.stat()


def ensure_same_source(source: Path, original: os.stat_result) -> None:
    current = source.stat(follow_symlinks=False)
    if not stat.S_ISDIR(current.st_mode):
        raise Draft2RepoError("source identity changed and is no longer a directory")
    if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
        raise Draft2RepoError("source directory identity changed during publication")


def remove_transients(source: Path) -> list[str]:
    removed: list[str] = []
    for root, dirs, files in os.walk(source, topdown=True, followlinks=False):
        root_path = Path(root)
        if ".git" in dirs:
            dirs.remove(".git")
        for name in list(dirs):
            if name in TRANSIENT_DIRS:
                path = root_path / name
                if path.is_symlink():
                    path.unlink()
                else:
                    shutil.rmtree(path)
                dirs.remove(name)
                removed.append(path.relative_to(source).as_posix() + "/")
        for name in files:
            if name in TRANSIENT_FILES or name.endswith((".pyc", ".pyo")):
                path = root_path / name
                path.unlink()
                removed.append(path.relative_to(source).as_posix())
    return sorted(removed)


def scan_source(source: Path) -> dict[str, Any]:
    secrets: list[str] = []
    oversized: list[str] = []
    nested_git: list[str] = []
    regular_files = 0
    total_bytes = 0
    root_git = source / ".git"
    for root, dirs, files in os.walk(source, topdown=True, followlinks=False):
        root_path = Path(root)
        for name in list(dirs):
            path = root_path / name
            rel = path.relative_to(source).as_posix()
            if path.is_symlink():
                continue
            if name == ".git":
                if path != root_git:
                    nested_git.append(rel)
                dirs.remove(name)
        for name in files:
            path = root_path / name
            if path.is_symlink():
                continue
            rel = path.relative_to(source).as_posix()
            if rel.startswith(".git/"):
                continue
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                continue
            regular_files += 1
            total_bytes += info.st_size
            if SECRET_NAME_RE.search(rel):
                secrets.append(rel)
            if info.st_size >= GITHUB_MAX_FILE_BYTES:
                oversized.append(f"{rel} ({info.st_size} bytes)")
    if secrets:
        raise Draft2RepoError("suspicious secret-like filenames found:\n" + "\n".join(secrets))
    if oversized:
        raise Draft2RepoError("files meet or exceed GitHub's 100 MiB limit:\n" + "\n".join(oversized))
    if nested_git:
        raise Draft2RepoError("nested Git repositories found:\n" + "\n".join(nested_git))
    if regular_files == 0:
        raise Draft2RepoError("source folder contains no regular files")
    return {"regular_files": regular_files, "total_bytes": total_bytes}


def ensure_gitignore(source: Path) -> bool:
    path = source / ".gitignore"
    if path.exists():
        return False
    path.write_text(
        ".DS_Store\n__pycache__/\n*.py[cod]\n.pytest_cache/\n.mypy_cache/\n.ruff_cache/\n",
        encoding="ascii",
    )
    return True


def check_gh_auth(org: str) -> None:
    run(["gh", "auth", "status", "-h", "github.com"])
    identity = json.loads(run(["gh", "api", "user"]).stdout)
    # A personal account is a valid repository owner even though it has no
    # organization-membership endpoint. Keep the organization membership
    # check for actual organizations.
    if str(identity.get("login", "")).casefold() == org.casefold():
        return
    membership = run(["gh", "api", f"user/memberships/orgs/{org}"], check=False)
    if membership.returncode != 0:
        detail = (membership.stderr or membership.stdout).strip()
        raise Draft2RepoError(f"could not verify GitHub owner access for {org}: {detail}")
    document = json.loads(membership.stdout)
    if document.get("state") != "active":
        raise Draft2RepoError(f"GitHub organization membership is not active: {org}")


def check_repo_absent(org: str, repo: str) -> None:
    result = run(["gh", "repo", "view", f"{org}/{repo}", "--json", "nameWithOwner"], check=False)
    if result.returncode == 0:
        raise Draft2RepoError(f"refusing to overwrite existing repository: {org}/{repo}")


def check_ssh(ssh_host: str) -> str:
    result = run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-T",
            f"git@{ssh_host}",
        ],
        check=False,
    )
    output = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
    if "successfully authenticated" not in output:
        raise Draft2RepoError(f"GitHub SSH authentication failed for {ssh_host}:\n{output}")
    return output


def ensure_git_identity() -> tuple[str, str]:
    name = run(["git", "config", "--get", "user.name"], check=False).stdout.strip()
    email = run(["git", "config", "--get", "user.email"], check=False).stdout.strip()
    if not name or not email:
        raise Draft2RepoError("git user.name and user.email must be configured")
    return name, email


def init_or_check_git(source: Path, branch: str) -> None:
    git_dir = source / ".git"
    if not git_dir.exists():
        run(["git", "init", "-b", branch], cwd=source)
        return
    if not git_dir.is_dir():
        raise Draft2RepoError("source .git must be a directory")
    inside = run(["git", "rev-parse", "--show-toplevel"], cwd=source).stdout.strip()
    if Path(inside).resolve() != source:
        raise Draft2RepoError("source is not the root of its Git repository")
    current = run(["git", "branch", "--show-current"], cwd=source).stdout.strip()
    if current and current != branch:
        raise Draft2RepoError(f"existing Git branch {current!r} differs from requested {branch!r}")


def configure_origin(source: Path, remote_url: str) -> None:
    result = run(["git", "remote", "get-url", "origin"], cwd=source, check=False)
    if result.returncode == 0:
        existing = result.stdout.strip()
        if existing != remote_url:
            raise Draft2RepoError(
                f"existing origin differs; refusing replacement:\nexisting={existing}\nrequested={remote_url}"
            )
        return
    run(["git", "remote", "add", "origin", remote_url], cwd=source)


def create_commit(source: Path, message: str) -> str:
    run(["git", "add", "-A"], cwd=source)
    staged = run(["git", "diff", "--cached", "--quiet"], cwd=source, check=False)
    if staged.returncode == 1:
        run(["git", "commit", "-m", message], cwd=source)
    elif staged.returncode != 0:
        raise Draft2RepoError("could not inspect staged changes")
    head = run(["git", "rev-parse", "HEAD"], cwd=source, check=False)
    if head.returncode != 0:
        raise Draft2RepoError("no commit exists after staging source files")
    return head.stdout.strip()


def remote_branch_sha(source: Path, branch: str) -> str:
    result = run(["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"], cwd=source)
    rows = [row for row in result.stdout.splitlines() if row.strip()]
    if len(rows) != 1:
        raise Draft2RepoError(f"expected one remote branch row, found {len(rows)}")
    return rows[0].split()[0]


def github_branch_sha(org: str, repo: str, branch: str, expected: str) -> str:
    last_error = ""
    for _ in range(10):
        result = run(
            ["gh", "api", f"repos/{org}/{repo}/commits/{branch}", "--jq", ".sha"],
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip() == expected:
            return expected
        last_error = (result.stderr or result.stdout).strip()
        time.sleep(1)
    raise Draft2RepoError(f"GitHub API branch SHA did not converge to {expected}: {last_error}")


def write_receipt(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def delete_verified_source(source: Path, original: os.stat_result) -> None:
    ensure_same_source(source, original)
    parent = source.parent
    quarantine = parent / f".{source.name}.draft2repo-delete-{uuid.uuid4().hex}"
    if quarantine.exists():
        raise Draft2RepoError(f"cleanup quarantine unexpectedly exists: {quarantine}")
    source.rename(quarantine)
    moved = quarantine.stat(follow_symlinks=False)
    if (moved.st_dev, moved.st_ino) != (original.st_dev, original.st_ino):
        raise Draft2RepoError(f"cleanup identity mismatch; retained quarantine: {quarantine}")
    shutil.rmtree(quarantine)


def default_receipt(org: str, repo: str) -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    return Path.home() / ".codex" / "draft2repo-receipts" / f"{org}--{repo}--{stamp}.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--visibility", choices=("private", "public", "internal"), default="private")
    parser.add_argument("--ssh-host", default="github.com")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--commit-message", default="Initial import")
    parser.add_argument("--cleanup", choices=("none", "transients", "delete-source"), default="transients")
    parser.add_argument("--yes-delete-source", action="store_true")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    validate_name("organization", args.org)
    validate_name("repository name", args.repo)
    validate_name("branch", args.branch)
    if args.cleanup == "delete-source" and not args.yes_delete_source:
        raise Draft2RepoError("delete-source requires --yes-delete-source")
    for tool in ("gh", "git", "ssh"):
        require_tool(tool)

    source, original_stat = resolve_source(args.source)
    check_gh_auth(args.org)
    check_repo_absent(args.org, args.repo)
    ssh_identity = check_ssh(args.ssh_host)
    git_name, git_email = ensure_git_identity()
    initial_scan = scan_source(source)
    receipt = (args.receipt or default_receipt(args.org, args.repo)).expanduser().resolve()
    try:
        receipt.relative_to(source)
    except ValueError:
        pass
    else:
        raise Draft2RepoError("receipt path must be outside the source folder")

    remote_url = f"git@{args.ssh_host}:{args.org}/{args.repo}.git"
    plan = {
        "branch": args.branch,
        "cleanup": args.cleanup,
        "git_identity": {"name": git_name, "email": git_email},
        "organization": args.org,
        "receipt": str(receipt),
        "remote_url": remote_url,
        "repository": args.repo,
        "source": str(source),
        "source_scan": initial_scan,
        "ssh_identity": ssh_identity,
        "visibility": args.visibility,
    }
    if args.dry_run:
        print(json.dumps({"status": "DRY_RUN_OK", **plan}, indent=2, sort_keys=True))
        return 0

    removed = remove_transients(source) if args.cleanup in {"transients", "delete-source"} else []
    gitignore_created = ensure_gitignore(source)
    final_scan = scan_source(source)
    ensure_same_source(source, original_stat)

    init_or_check_git(source, args.branch)
    configure_origin(source, remote_url)
    commit_sha = create_commit(source, args.commit_message)
    worktree_status = run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"], cwd=source
    ).stdout
    if worktree_status:
        raise Draft2RepoError("local worktree is not clean after the publication commit")

    run(["gh", "repo", "create", f"{args.org}/{args.repo}", f"--{args.visibility}"])
    repo_created = True
    try:
        run(["git", "push", "-u", "origin", args.branch], cwd=source)
        ssh_sha = remote_branch_sha(source, args.branch)
        api_sha = github_branch_sha(args.org, args.repo, args.branch, commit_sha)
        if ssh_sha != commit_sha or api_sha != commit_sha:
            raise Draft2RepoError(
                f"remote verification mismatch: local={commit_sha} ssh={ssh_sha} api={api_sha}"
            )
        repo_document = json.loads(
            run(
                [
                    "gh",
                    "repo",
                    "view",
                    f"{args.org}/{args.repo}",
                    "--json",
                    "nameWithOwner,url,sshUrl,isPrivate,defaultBranchRef",
                ]
            ).stdout
        )
        default_ref = repo_document.get("defaultBranchRef") or {}
        if default_ref.get("name") != args.branch:
            run(["gh", "repo", "edit", f"{args.org}/{args.repo}", "--default-branch", args.branch])
            repo_document = json.loads(
                run(
                    [
                        "gh",
                        "repo",
                        "view",
                        f"{args.org}/{args.repo}",
                        "--json",
                        "nameWithOwner,url,sshUrl,isPrivate,defaultBranchRef",
                    ]
                ).stdout
            )
        document: dict[str, Any] = {
            "schema_version": "draft2repo-receipt/1.0.0",
            "created_at": utc_now(),
            "organization": args.org,
            "repository": args.repo,
            "visibility": args.visibility,
            "github_url": repo_document["url"],
            "github_ssh_url": repo_document["sshUrl"],
            "configured_remote_url": remote_url,
            "push_transport": "ssh",
            "branch": args.branch,
            "default_branch": (repo_document.get("defaultBranchRef") or {}).get("name"),
            "commit_sha": commit_sha,
            "ssh_remote_sha": ssh_sha,
            "github_api_sha": api_sha,
            "remote_verified": True,
            "source_path": str(source),
            "source_scan": final_scan,
            "transients_removed": removed,
            "gitignore_created": gitignore_created,
            "cleanup_requested": args.cleanup,
            "source_deleted": False,
        }
        write_receipt(receipt, document)
        if args.cleanup == "delete-source":
            delete_verified_source(source, original_stat)
            document["source_deleted"] = True
            document["source_deleted_at"] = utc_now()
            write_receipt(receipt, document)
        print(
            json.dumps(
                {
                    "status": "DRAFT2REPO_OK",
                    "repository": f"{args.org}/{args.repo}",
                    "branch": args.branch,
                    "commit_sha": commit_sha,
                    "push_transport": "ssh",
                    "receipt": str(receipt),
                    "source_deleted": document["source_deleted"],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    except BaseException as exc:
        if repo_created:
            print(
                f"DRAFT2REPO_PARTIAL remote repository may exist: https://github.com/{args.org}/{args.repo}",
                file=sys.stderr,
            )
        raise exc


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Draft2RepoError as exc:
        print(f"DRAFT2REPO_ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2)
