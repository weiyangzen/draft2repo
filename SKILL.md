---
name: draft2repo
description: "Publish an existing local draft folder as a new GitHub organization repository: create the named repo, initialize or reuse the local Git repository, point origin at an SSH URL, commit and push a branch, verify the remote commit, and optionally delete the verified local source folder. Use when Codex is asked to turn a local folder into a GitHub repo, push a draft to an organization over SSH, migrate a non-Git directory to GitHub, or clean up the local copy after a verified upload."
---

# Draft2repo

Use the bundled script for the state-changing workflow. It fails closed before destructive cleanup and writes a receipt outside the source folder.

## Collect Inputs

Require:

- GitHub organization or owner.
- Repository name.
- Existing local folder.

Default to a private repository. Ask only when public/internal visibility materially matters and the user did not specify it.

Interpret an explicit cleanup answer of `Y`, `yes`, or “清理本地文件夹” as `--cleanup delete-source`. State plainly that this deletes the entire local source folder only after the pushed branch and commit are verified. Otherwise use `--cleanup transients`, which removes only `.DS_Store`, Python bytecode, and common tool caches.

## Preflight

1. Resolve the folder to an absolute, non-symlink directory.
2. Check `gh auth status`, Git identity, organization access, repository-name availability, suspicious secret filenames, nested Git repositories, and files at or above GitHub's 100 MiB limit.
3. Select an SSH host that authenticates to GitHub. Respect the user's SSH config aliases, for example `github.com-codex`; do not silently fall back to HTTPS.
4. Use `--dry-run` first when the SSH host, visibility, cleanup meaning, or source safety is uncertain.

## Publish

Run:

```bash
python3 "$CODEX_HOME/skills/draft2repo/scripts/draft2repo.py" \
  --org ORG \
  --repo REPO \
  --source /absolute/path/to/folder \
  --visibility private \
  --ssh-host github.com \
  --cleanup transients
```

For explicit full local cleanup, add both:

```bash
--cleanup delete-source --yes-delete-source
```

The script performs this ordered transaction:

1. Clean transient files and run safety checks.
2. Initialize Git with the requested branch when needed.
3. Create `ORG/REPO` with `gh repo create`.
4. Set `origin` to `git@SSH_HOST:ORG/REPO.git`.
5. Stage all source files, create the requested commit, and push over SSH.
6. Compare local `HEAD`, SSH `git ls-remote`, and GitHub API commit identities.
7. Write a mode-`0600` JSON receipt beneath `~/.codex/draft2repo-receipts/` unless `--receipt` is supplied.
8. Only after all verification succeeds, delete the source folder when explicitly authorized.

Do not manually delete the folder if the script reports a verification or cleanup refusal. Do not rewrite history, force-push, overwrite an existing GitHub repository, replace a nonmatching existing `origin`, or bypass a suspicious-file finding unless the user explicitly resolves that condition.

## Verify Completion

Treat completion as proven only when all of the following agree:

- `gh repo view ORG/REPO` returns the intended repository and visibility.
- `ssh_url` is the expected SSH URL.
- The remote default branch is the requested branch.
- Local `HEAD`, SSH `ls-remote`, GitHub API branch SHA, and receipt `commit_sha` are identical.
- The receipt reports `remote_verified=true` and `push_transport=ssh`.
- For `delete-source`, the original folder no longer exists and the receipt reports `source_deleted=true`.

When the source was deleted, perform final verification from the receipt and remote API rather than recreating the local folder.
