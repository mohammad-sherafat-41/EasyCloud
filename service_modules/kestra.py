"""Small Kestra OSS REST client used by WorkflowAsService.

Credentials are read from the process environment and are never persisted here.
The adapter deliberately contains no workflow scheduling or retry engine.
"""
import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request


def _config():
    base = os.environ.get("KESTRA_URL", "").strip().rstrip("/")
    if not base:
        raise RuntimeError("KESTRA_URL is required")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise RuntimeError("KESTRA_URL must be an HTTP(S) URL without embedded credentials")
    tenant = os.environ.get("KESTRA_TENANT", "main").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", tenant):
        raise RuntimeError("Invalid KESTRA_TENANT")
    return base, tenant


def _headers():
    headers = {"Accept": "application/json", "User-Agent": "mini-cloud-workflow-adapter"}
    token = os.environ.get("KESTRA_API_TOKEN", "")
    username = os.environ.get("KESTRA_USERNAME", "")
    password = os.environ.get("KESTRA_PASSWORD", "")
    if token:
        headers["Authorization"] = "Bearer " + token
    elif username and password:
        raw = (username + ":" + password).encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
    return headers


def _request(method, path, body=None, content_type=None, timeout=15):
    base, _ = _config()
    url = base + path
    headers = _headers()
    data = body
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read(4 * 1024 * 1024)
            if not payload:
                return response.status, {}
            content = payload.decode("utf-8")
            try:
                return response.status, json.loads(content)
            except ValueError:
                return response.status, content
    except urllib.error.HTTPError as exc:
        # Do not expose response bodies: they may contain flow inputs or secrets.
        raise RuntimeError("Kestra API request failed with HTTP " + str(exc.code)) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise RuntimeError("Kestra API is unreachable") from None


def _segment(value, label):
    value = str(value or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        raise ValueError("Invalid " + label)
    return urllib.parse.quote(value, safe="")


def health():
    base, tenant = _config()
    status, payload = _request("GET", "/api/v1/" + _segment(tenant, "tenant") + "/flows?size=1")
    return {"ok": status == 200, "url": base, "tenant": tenant}


def create_flow(yaml_source):
    if not isinstance(yaml_source, str) or not yaml_source.strip() or len(yaml_source) > 1024 * 1024:
        raise ValueError("Flow YAML must contain 1 byte to 1 MiB")
    _, tenant = _config()
    status, result = _request(
        "POST", "/api/v1/" + _segment(tenant, "tenant") + "/flows",
        yaml_source.encode("utf-8"), "application/x-yaml",
    )
    return result


def trigger(namespace, flow_id, inputs=None):
    _, tenant = _config()
    namespace = str(namespace or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", namespace):
        raise ValueError("Invalid Kestra namespace")
    flow_id = _segment(flow_id, "flow id")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict) or len(inputs) > 100:
        raise ValueError("Flow inputs must be an object with at most 100 fields")
    for key, value in inputs.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,99}", str(key)):
            raise ValueError("Invalid flow input name")
        if not isinstance(value, (str, int, float, bool)):
            raise ValueError("Flow inputs must be scalar values; use FILE inputs for large payloads")
    boundary = "----MiniCloudKestraFormBoundary"
    chunks = []
    for key, value in inputs.items():
        chunks.extend([
            ("--" + boundary + "\r\n").encode(),
            ('Content-Disposition: form-data; name="' + key + '"\r\n\r\n').encode(),
            str(value).encode("utf-8"),
            b"\r\n",
        ])
    chunks.append(("--" + boundary + "--\r\n").encode())
    body = b"".join(chunks) if inputs else None
    content_type = "multipart/form-data; boundary=" + boundary if body else None
    path = "/api/v1/" + _segment(tenant, "tenant") + "/executions/" + \
        urllib.parse.quote(namespace, safe="") + "/" + flow_id
    _, result = _request("POST", path, body, content_type)
    return result


def get_execution(execution_id):
    _, tenant = _config()
    execution_id = _segment(execution_id, "execution id")
    _, result = _request(
        "GET", "/api/v1/" + _segment(tenant, "tenant") + "/executions/" + execution_id
    )
    return result


def cancel_execution(execution_id):
    _, tenant = _config()
    execution_id = _segment(execution_id, "execution id")
    _, result = _request(
        "DELETE", "/api/v1/" + _segment(tenant, "tenant") +
        "/executions/" + execution_id + "/actions/kill"
    )
    return result


def list_executions(namespace, flow_id, size=20):
    _, tenant = _config()
    namespace = urllib.parse.quote(str(namespace), safe="")
    flow_id = _segment(flow_id, "flow id")
    if not isinstance(size, int) or size < 1 or size > 100:
        raise ValueError("size must be between 1 and 100")
    query = urllib.parse.urlencode({"size": size})
    _, result = _request(
        "GET", "/api/v1/" + _segment(tenant, "tenant") +
        "/executions/flows/" + namespace + "/" + flow_id + "?" + query
    )
    return result
