# Artifact storage

The artifact metadata manager stores files locally with SQLite metadata. The optional S3-compatible adapter in service_modules/object_storage.py uploads shared source snapshots and APK build outputs so Kubernetes workers on other nodes can access them. Local SQLite metadata is still single-host.

## API

- initialize()
- put_bytes(filename, data, content_type, metadata, owner, max_bytes)
- put_file(path, filename, content_type, metadata, owner, max_bytes)
- get_artifact(artifact_id)
- read_bytes(artifact_id, owner)
- list_artifacts(owner, limit)
- delete_artifact(artifact_id, owner)

Artifacts use opaque UUID identifiers, sanitized display names, SHA-256 checksums, atomic writes and owner-scoped reads/deletes. The default storage root is /opt/apps/server-dashboard/artifacts; override it with MINICLOUD_ARTIFACTS_ROOT.

## Metadata convention

Build integrations should attach repository URL, commit SHA, workflow ID, execution ID, build variant, runtime/toolchain versions and trace ID. Never attach credentials, private key material or raw environment dumps.

## Production deployment

For multi-node Kubernetes, configure S3-compatible object storage (for example MinIO) as the shared object layer. Set MINICLOUD_OBJECT_STORE_BUCKET and the optional endpoint/region/credentials. The source snapshot module creates a short-lived signed read URL; the Android builder publishes APK objects and the dashboard creates 5-minute download URLs. The local SQLite metadata and local artifact store are still single-host. A shared metadata database, retention cleanup, quotas and authenticated audit records remain production follow-ups. See [object storage](object-storage.md).
