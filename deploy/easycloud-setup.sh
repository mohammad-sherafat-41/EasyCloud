#!/usr/bin/env bash
set -euo pipefail

# EasyCloudSetup: Portable, isolated deployment script for VM, Docker, or Kubernetes.
MODE="docker"
DOMAIN=""
PORT="8090"
NAMESPACE="easycloud"
IMAGE="easycloud:latest"
DRY_RUN="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="${2:-docker}"; shift 2 ;;
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --port) PORT="${2:-8090}"; shift 2 ;;
    --namespace) NAMESPACE="${2:-easycloud}"; shift 2 ;;
    --image) IMAGE="${2:-easycloud:latest}"; shift 2 ;;
    --dry-run) DRY_RUN="true"; shift ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

echo "[EasyCloudSetup] mode=$MODE port=$PORT namespace=$NAMESPACE domain=${DOMAIN:-none} dry_run=$DRY_RUN"

run_or_echo() {
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "[DRY-RUN] $*"
  else
    eval "$@"
  fi
}

# Print PIDs listening on TCP $1 (one per line). Tries every available
# tool, plain and via passwordless sudo: without root, ss/fuser/lsof hide
# PIDs of other users' processes (e.g. a root systemd dashboard), which
# previously made this return empty while the port was in fact busy.
port_listener_pids() {
  local port="$1"
  {
    if command -v ss >/dev/null 2>&1; then
      ss -tlnpH "sport = :${port}" 2>/dev/null \
        | grep -oE 'pid=[0-9]+' | cut -d= -f2 || true
      sudo -n ss -tlnpH "sport = :${port}" 2>/dev/null \
        | grep -oE 'pid=[0-9]+' | cut -d= -f2 || true
    fi
    if command -v fuser >/dev/null 2>&1; then
      fuser "${port}/tcp" 2>/dev/null | tr -s ' ' '\n' | grep -E '^[0-9]+$' || true
      sudo -n fuser "${port}/tcp" 2>/dev/null | tr -s ' ' '\n' | grep -E '^[0-9]+$' || true
    fi
    if command -v lsof >/dev/null 2>&1; then
      lsof -ti "tcp:${port}" -sTCP:LISTEN 2>/dev/null || true
      sudo -n lsof -ti "tcp:${port}" -sTCP:LISTEN 2>/dev/null || true
    fi
  } | sort -un
}

# True if 127.0.0.1:$1 cannot be bound (someone is listening), regardless
# of whether we can see the holder's PID.
port_is_busy() {
  local port="$1"
  if command -v python3 >/dev/null 2>&1; then
    ! python3 - "$port" <<'PYEOF' 2>/dev/null
import socket, sys
s = socket.socket()
try:
    s.bind(("127.0.0.1", int(sys.argv[1])))
except OSError:
    sys.exit(1)
s.close()
PYEOF
  else
    (exec 3<>"/dev/tcp/127.0.0.1/${port}") 2>/dev/null
  fi
}

# Always-on diagnostics so a bind failure is never silent.
print_port_diagnostics() {
  local port="$1"
  echo "[EasyCloudSetup] --- port ${port} diagnostics ---"
  echo "[EasyCloudSetup] running as: $(id 2>/dev/null || whoami)"
  if sudo -n true 2>/dev/null; then
    echo "[EasyCloudSetup] passwordless sudo: available"
  else
    echo "[EasyCloudSetup] passwordless sudo: NOT available (holder PIDs of other users/root may be hidden)"
  fi
  echo "[EasyCloudSetup] ss -tlnp (plain):"
  ss -tlnp "sport = :${port}" 2>&1 || echo "  (ss unavailable/failed)"
  echo "[EasyCloudSetup] ss -tlnp (sudo -n):"
  sudo -n ss -tlnp "sport = :${port}" 2>&1 || echo "  (sudo ss unavailable/failed)"
  echo "[EasyCloudSetup] docker containers publishing ${port}:"
  docker ps -a --filter "publish=${port}" \
    --format '  {{.ID}} {{.Names}} {{.Ports}} {{.Status}}' 2>&1 || echo "  (docker unavailable/failed)"
  echo "[EasyCloudSetup] systemd units matching easycloud*infra* dashboard:"
  systemctl list-units --all --no-legend '*easycloud*' '*infra*' 2>&1 | head -n 20 || echo "  (systemctl unavailable/failed)"
  echo "[EasyCloudSetup] --- end diagnostics ---"
}

# Free 127.0.0.1:$1 from a previous non-Docker EasyCloud dashboard.
# Stops only processes that are clearly ours (dashboard/server.py, an
# easycloud command line, an easycloud* systemd unit, or a stale
# docker-proxy). Any other holder is reported and left untouched.
# If the port is busy but the holder cannot be identified (hidden PID),
# fail here with diagnostics instead of a raw docker bind error.
free_port_from_old_dashboard() {
  local port="$1" pid cmdline unit waited
  local pids
  print_port_diagnostics "$port"
  pids="$(port_listener_pids "$port" || true)"
  if [[ -z "$pids" ]]; then
    if port_is_busy "$port"; then
      echo "[EasyCloudSetup] ERROR: port ${port} is busy but holder PID is not visible to $(whoami)." >&2
      echo "[EasyCloudSetup] Likely a root/other-user process (e.g. systemd dashboard) and no passwordless sudo." >&2
      echo "[EasyCloudSetup] Fix on server: stop that service, grant runner passwordless sudo for ss/fuser/systemctl, or deploy with --port <other>." >&2
      exit 1
    fi
    echo "[EasyCloudSetup] Port ${port} is free."
    return 0
  fi
  for pid in $pids; do
    [[ "$pid" == "$$" ]] && continue
    cmdline="$(tr '\0' ' ' <"/proc/${pid}/cmdline" 2>/dev/null || ps -p "$pid" -o args= 2>/dev/null || true)"
    unit="$(grep -oE 'easycloud[A-Za-z0-9_.-]*\.service' "/proc/${pid}/cgroup" 2>/dev/null | head -n1 || true)"
    if [[ -n "$unit" ]] || [[ "$cmdline" == *dashboard/server.py* ]] \
       || [[ "${cmdline,,}" == *easycloud* ]] || [[ "$cmdline" == *docker-proxy* ]]; then
      echo "[EasyCloudSetup] Port ${port} held by previous EasyCloud process pid=${pid} unit=${unit:-none}: ${cmdline}"
      if [[ -n "$unit" ]] && command -v systemctl >/dev/null 2>&1; then
        systemctl stop "$unit" 2>/dev/null || sudo -n systemctl stop "$unit" 2>/dev/null || true
      fi
      if kill -0 "$pid" 2>/dev/null; then
        kill -TERM "$pid" 2>/dev/null || sudo -n kill -TERM "$pid" 2>/dev/null || true
        waited=0
        while kill -0 "$pid" 2>/dev/null && [[ "$waited" -lt 5 ]]; do
          sleep 1; waited=$((waited + 1))
        done
        kill -KILL "$pid" 2>/dev/null || sudo -n kill -KILL "$pid" 2>/dev/null || true
      fi
    else
      echo "[EasyCloudSetup] ERROR: port ${port} is held by an unrelated process pid=${pid}: ${cmdline}" >&2
      ps -p "$pid" -o pid,user,args >&2 2>/dev/null || true
      echo "[EasyCloudSetup] Refusing to kill it. Free port ${port} or deploy with --port <other>." >&2
      exit 1
    fi
  done
  waited=0
  while port_is_busy "$port" && [[ "$waited" -lt 5 ]]; do
    sleep 1; waited=$((waited + 1))
  done
  if port_is_busy "$port"; then
    echo "[EasyCloudSetup] ERROR: port ${port} still in use after stopping old dashboard." >&2
    print_port_diagnostics "$port" >&2
    exit 1
  fi
  echo "[EasyCloudSetup] Port ${port} is free."
}

case "$MODE" in
  docker)
    if [[ "$DRY_RUN" != "true" ]] && ! command -v docker >/dev/null 2>&1; then
      echo "Docker not installed. Installing Docker..."
      curl -fsSL https://get.docker.com | sh
    fi
    run_or_echo "docker build -f deploy/Dockerfile.easycloud -t '$IMAGE' ."
    run_or_echo "docker network inspect easycloud_net >/dev/null 2>&1 || docker network create easycloud_net"
    run_or_echo "docker volume inspect easycloud_data >/dev/null 2>&1 || docker volume create easycloud_data"
    run_or_echo "docker rm -f easycloud-dashboard >/dev/null 2>&1 || true"
    if [[ "$DRY_RUN" != "true" ]]; then for cid in $(docker ps -aq --filter "publish=${PORT}"); do docker rm -f "$cid" >/dev/null 2>&1 || true; done; fi
    if [[ "$DRY_RUN" == "true" ]]; then
      echo "[DRY-RUN] free port ${PORT} from previous non-Docker EasyCloud dashboard if present"
    else
      free_port_from_old_dashboard "$PORT"
    fi
    run_or_echo "docker run -d --name easycloud-dashboard --restart unless-stopped \
      --cpus=1.0 --memory=512m --security-opt no-new-privileges:true \
      --network easycloud_net -v easycloud_data:/data \
      -p 127.0.0.1:${PORT}:8090 '$IMAGE'"
    echo "[EasyCloudSetup] Docker container easycloud-dashboard ready on 127.0.0.1:${PORT}"
    ;;

  k8s)
    INGRESS_BLOCK=""
    if [[ -n "$DOMAIN" ]]; then
      INGRESS_BLOCK=$(cat <<EOF
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: easycloud-dashboard
  namespace: ${NAMESPACE}
spec:
  rules:
    - host: ${DOMAIN}
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: easycloud-dashboard
                port:
                  number: ${PORT}
EOF
)
    fi
    MANIFEST=$(cat <<EOF
apiVersion: v1
kind: Namespace
metadata:
  name: ${NAMESPACE}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: easycloud-data
  namespace: ${NAMESPACE}
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 2Gi
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: easycloud-dashboard
  namespace: ${NAMESPACE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: easycloud-dashboard
  template:
    metadata:
      labels:
        app: easycloud-dashboard
    spec:
      containers:
        - name: easycloud-dashboard
          image: ${IMAGE}
          ports:
            - containerPort: 8090
          resources:
            requests:
              cpu: "100m"
              memory: "128Mi"
            limits:
              cpu: "500m"
              memory: "512Mi"
          securityContext:
            allowPrivilegeEscalation: false
            seccompProfile:
              type: RuntimeDefault
          volumeMounts:
            - name: data
              mountPath: /data
      volumes:
        - name: data
          persistentVolumeClaim:
            claimName: easycloud-data
---
apiVersion: v1
kind: Service
metadata:
  name: easycloud-dashboard
  namespace: ${NAMESPACE}
spec:
  selector:
    app: easycloud-dashboard
  ports:
    - port: ${PORT}
      targetPort: 8090
${INGRESS_BLOCK}
EOF
)
    if [[ "$DRY_RUN" == "true" ]]; then
      echo "$MANIFEST"
    else
      echo "$MANIFEST" | kubectl apply -f -
      kubectl -n "$NAMESPACE" rollout status deployment/easycloud-dashboard --timeout=120s
    fi
    ;;

  vm)
    run_or_echo "mkdir -p /opt/easycloud"
    run_or_echo "cp -r dashboard service_modules integration_platform workflow-templates /opt/easycloud/"
    run_or_echo "python3 -m pip install -q -r /opt/easycloud/dashboard/requirements.txt"
    echo "[EasyCloudSetup] VM files staged at /opt/easycloud (run: python3 /opt/easycloud/dashboard/server.py)"
    ;;

  *)
    echo "Unsupported mode: $MODE (use docker | k8s | vm)" >&2
    exit 1
    ;;
esac
