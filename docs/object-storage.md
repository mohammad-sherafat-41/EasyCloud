# Shared object storage

The optional adapter in service_modules/object_storage.py supports AWS S3 and
S3-compatible services such as MinIO. It uses boto3 and the standard AWS
credential chain; explicit credentials are optional.

Environment:

- MINICLOUD_OBJECT_STORE_BUCKET (required to enable the adapter)
- MINICLOUD_OBJECT_STORE_ENDPOINT (optional, e.g. MinIO endpoint)
- MINICLOUD_OBJECT_STORE_REGION (default: us-east-1)
- MINICLOUD_OBJECT_STORE_ACCESS_KEY (optional)
- MINICLOUD_OBJECT_STORE_SECRET_KEY (optional)

Install boto3 in the dashboard/API runtime when enabling the adapter. Keep the
bucket private and grant the API identity only the required object operations.
Use a separate, least-privilege worker identity for reads where possible.

The source snapshot module uploads a second copy to the configured bucket and
returns a 10-minute presigned GET URL. Treat that URL as a bearer secret:
deliver it directly into a short-lived Kubernetes Secret, do not persist it in
workflow history, logs, dashboard HTML or Git. The Kubernetes init container
checks the SHA-256 before extracting and rejects links and device files.

The existing SQLite artifact metadata remains local to the API host. This
adapter makes object bytes accessible across nodes; production multi-replica
deployment still needs a shared metadata database or a deliberate metadata
replication strategy. Do not claim high availability from object storage alone.
