#!/usr/bin/env python3
"""Upload build outputs to a private S3-compatible bucket."""
import hashlib
import json
import os
from pathlib import Path

import boto3

path = Path(os.environ.get("APK_PATH", "/workspace/artifacts/app-release.apk"))
bucket = os.environ["MINICLOUD_OBJECT_STORE_BUCKET"]
source_id = os.environ.get("MINICLOUD_SOURCE_ID", "unknown")
commit = os.environ.get("MINICLOUD_COMMIT_SHA", "unknown")
key = "build-artifacts/%s/%s/%s" % (source_id, commit, path.name)
digest = hashlib.sha256()
with path.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
digest = digest.hexdigest()
kwargs = {
    "region_name": os.environ.get("MINICLOUD_OBJECT_STORE_REGION") or "us-east-1",
    "endpoint_url": os.environ.get("MINICLOUD_OBJECT_STORE_ENDPOINT") or None,
}
if os.environ.get("MINICLOUD_OBJECT_STORE_ACCESS_KEY") and os.environ.get("MINICLOUD_OBJECT_STORE_SECRET_KEY"):
    kwargs["aws_access_key_id"] = os.environ["MINICLOUD_OBJECT_STORE_ACCESS_KEY"]
    kwargs["aws_secret_access_key"] = os.environ["MINICLOUD_OBJECT_STORE_SECRET_KEY"]
client = boto3.client("s3", **kwargs)
client.upload_file(
    str(path), bucket, key,
    ExtraArgs={
        "ContentType": "application/vnd.android.package-archive",
        "Metadata": {"sha256": digest, "commit-sha": commit},
    },
)
print(json.dumps({
    "bucket": bucket, "object_key": key, "sha256": digest,
    "size_bytes": path.stat().st_size, "commit_sha": commit,
}))
