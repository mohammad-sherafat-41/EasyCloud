"""Commit-pinned source snapshots for remote build execution.

A snapshot is created from a Git object ID, never from a moving branch name.
The repository is fetched into a temporary bare repository and exported with
git archive. The temporary Git database is discarded after export.
"""
import os
import subprocess
import tempfile
from pathlib import Path

from . import artifacts, git_sources, object_storage


def _run(args, cwd, env, timeout):
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("Git snapshot operation failed (exit %s)" % result.returncode)
    return result.stdout.strip()


def create_snapshot(source_id, commit_sha, *, owner="", timeout=180,
                    max_bytes=1024 * 1024 * 1024):
    """Export a commit into an artifact and return immutable metadata."""
    source = git_sources.get_source(source_id)
    if not source:
        raise ValueError("Git source not found")
    if not isinstance(commit_sha, str) or len(commit_sha) not in (40, 64):
        raise ValueError("A full commit SHA is required")
    if any(ch not in "0123456789abcdefABCDEF" for ch in commit_sha):
        raise ValueError("Invalid commit SHA")
    if not isinstance(timeout, int) or timeout < 10 or timeout > 1800:
        raise ValueError("timeout must be between 10 and 1800 seconds")
    env = os.environ.copy()
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"})
    with tempfile.TemporaryDirectory(prefix="mini-cloud-snapshot-") as temp:
        root = Path(temp)
        repo = root / "repo.git"
        archive = root / "source.tar"
        _run(["init", "--bare", str(repo)], root, env, timeout)
        _run(["remote", "add", "origin", source["clone_url"]], repo, env, timeout)
        _run(["fetch", "--no-tags", "--depth=1", "origin", commit_sha], repo, env, timeout)
        resolved = _run(["rev-parse", "FETCH_HEAD^{commit}"], repo, env, timeout)
        if resolved.lower() != commit_sha.lower():
            raise RuntimeError("Fetched commit does not match requested SHA")
        with open(archive, "wb") as stream:
            proc = subprocess.run(
                ["git", "archive", "--format=tar", resolved], cwd=str(repo),
                env=env, stdout=stream, stderr=subprocess.PIPE,
                timeout=timeout, check=False,
            )
            if proc.returncode:
                raise RuntimeError("Unable to export Git source snapshot")
        if archive.stat().st_size > max_bytes:
            raise ValueError("Source snapshot exceeds configured size limit")
        artifact = artifacts.put_file(
            archive, "source-%s.tar" % resolved[:12],
            content_type="application/x-tar", owner=owner, max_bytes=max_bytes,
            metadata={
                "kind": "source-snapshot", "source_id": source_id,
                "repository_url": source["clone_url"], "ref": source["ref"],
                "commit_sha": resolved, "immutable": True,
            },
        )
        shared = None
        if object_storage.enabled():
            key = "source-snapshots/%s/%s.tar" % (source_id, resolved)
            shared = object_storage.upload_file(
                archive, key, content_type="application/x-tar"
            )
            shared["download_url"] = object_storage.presign_get(
                key, expires_seconds=600, filename=artifact["filename"]
            )
    return {
        "artifact_id": artifact["id"], "filename": artifact["filename"],
        "size_bytes": artifact["size_bytes"], "sha256": artifact["sha256"],
        "source_id": source_id, "commit_sha": resolved, "immutable": True,
        "shared_object": shared,
    }
