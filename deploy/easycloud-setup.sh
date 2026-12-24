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
