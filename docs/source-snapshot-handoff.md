# Commit-pinned source snapshot handoff

## Contract

The source connector detects repository changes. A build must never resolve a
branch again after an event is accepted. Pass the event's full commit_sha to
service_modules.source_snapshots.create_snapshot(source_id, commit_sha).

The snapshot service:
1. Fetches the exact commit object over Git transport into a temporary bare repo.
2. Verifies that FETCH_HEAD^{commit} equals the requested full SHA.
3. Exports the commit tree with git archive.
4. Stores the archive as an artifact with SHA-256 and commit metadata.
5. Removes the temporary Git database and export workspace.

The returned artifact ID and checksum are the stable handoff identity. A worker
must verify the checksum before extracting it. Do not pass credentials in Git
URLs or persist access tokens in workflow inputs.

## Current boundary

This module uses the configured local artifact backend. That is suitable for a
single-host worker or an initial acceptance test, but not a multi-node cluster.
For distributed execution, configure the S3-compatible object-store adapter
and provide a short-lived signed download URL through a Kubernetes Secret.
The API process and Kubernetes worker must not share an assumed local path.

## Worker extraction requirements

- Download into an isolated emptyDir volume.
- Verify SHA-256 before extraction.
- Reject absolute paths, parent traversal segments and unsafe links.
- Extract as the unprivileged build UID.
- Never mount the host filesystem or Docker socket into a build Job.
- Use an immutable builder image digest and resource quotas.

## Example

    from service_modules import source_snapshots

    snapshot = source_snapshots.create_snapshot(
        source_id="registered-source-id",
        commit_sha="40-character-commit-sha",
        owner="build-service",
    )
