"""Optional S3-compatible object storage adapter.

Requires boto3 only when enabled. Credentials are read from the standard AWS
credential chain or explicit environment variables; never pass them in workflow
inputs. The adapter intentionally returns opaque object keys and short-lived
presigned download URLs.
"""
import hashlib
import os
from pathlib import Path


def enabled():
    return bool(os.environ.get("MINICLOUD_OBJECT_STORE_BUCKET"))


def _client():
    try:
        import boto3
    except ImportError:
        raise RuntimeError("Install boto3 to enable S3-compatible object storage") from None
    endpoint = os.environ.get("MINICLOUD_OBJECT_STORE_ENDPOINT") or None
    region = os.environ.get("MINICLOUD_OBJECT_STORE_REGION") or "us-east-1"
    kwargs = {"region_name": region, "endpoint_url": endpoint}
    access = os.environ.get("MINICLOUD_OBJECT_STORE_ACCESS_KEY")
    secret = os.environ.get("MINICLOUD_OBJECT_STORE_SECRET_KEY")
    if access and secret:
        kwargs.update({"aws_access_key_id": access, "aws_secret_access_key": secret})
    return boto3.client("s3", **kwargs)


def upload_file(path, object_key, *, content_type="application/octet-stream"):
    source = Path(path)
    if not source.is_file():
        raise ValueError("Object source file does not exist")
    bucket = os.environ.get("MINICLOUD_OBJECT_STORE_BUCKET")
    if not bucket:
        raise RuntimeError("Object storage is not configured")
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    _client().upload_file(
        str(source), bucket, object_key,
        ExtraArgs={"ContentType": str(content_type)[:200], "Metadata": {"sha256": digest.hexdigest()}},
    )
    return {"bucket": bucket, "object_key": object_key, "sha256": digest.hexdigest(),
            "size_bytes": source.stat().st_size}


def presign_get(object_key, *, expires_seconds=600, filename=None):
    if not isinstance(expires_seconds, int) or expires_seconds < 60 or expires_seconds > 3600:
        raise ValueError("expires_seconds must be between 60 and 3600")
    bucket = os.environ.get("MINICLOUD_OBJECT_STORE_BUCKET")
    if not bucket:
        raise RuntimeError("Object storage is not configured")
    params = {"Bucket": bucket, "Key": object_key}
    if filename:
        safe = Path(str(filename)).name.replace('"', "").replace("\\", "_")
        params["ResponseContentDisposition"] = 'attachment; filename="' + safe[:180] + '"'
    return _client().generate_presigned_url(
        "get_object", Params=params, ExpiresIn=expires_seconds
    )



def list_objects(prefix="build-artifacts/", limit=100):
    if not isinstance(limit, int) or limit < 1 or limit > 500:
        raise ValueError("limit must be between 1 and 500")
    bucket = os.environ.get("MINICLOUD_OBJECT_STORE_BUCKET")
    if not bucket:
        raise RuntimeError("Object storage is not configured")
    response = _client().list_objects_v2(Bucket=bucket, Prefix=str(prefix)[:512], MaxKeys=limit)
    return [
        {"object_key": item["Key"], "size_bytes": item["Size"],
         "last_modified": item["LastModified"].isoformat()}
        for item in response.get("Contents", [])
    ]

def delete_object(object_key):
    bucket = os.environ.get("MINICLOUD_OBJECT_STORE_BUCKET")
    if not bucket:
        raise RuntimeError("Object storage is not configured")
    _client().delete_object(Bucket=bucket, Key=object_key)
    return True
