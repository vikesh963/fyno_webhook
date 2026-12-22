#!/usr/bin/env bash
# Build and deploy the Fyno webhook on a k3s node (docker runtime), in namespace "fyno".
#
#   Manual (as root on the server):   bash deploy/deploy.sh <host-name>
#   Jenkins:                          TAG=<sha> NO_BUILD=1 SKIP_BOOTSTRAP=1 bash deploy/deploy.sh <host>
#
# Safe to run again for every update; only the fyno namespace is touched.
set -euo pipefail
export KUBECONFIG=${KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}
HOSTS=${1:?usage: deploy.sh <host>[,<host>...]   e.g. fyno.taplend.in,fyno.216-48-183-171.sslip.io}
# only plain host names (letters, digits, dots, dashes), comma separated
echo "$HOSTS" | grep -Eq '^[A-Za-z0-9.-]+(,[A-Za-z0-9.-]+)*$' || { echo "bad host list: $HOSTS"; exit 1; }
HOST=${HOSTS%%,*}                                               # first = main address
RULE=$(echo "$HOSTS" | sed -E 's/([^,]+)/Host(`\1`)/g; s/,/ || /g')  # Host(`a`) || Host(`b`)
cd "$(dirname "$0")/.."
TAG=${TAG:-$(date +%Y%m%d%H%M%S)}

if [ "${NO_BUILD:-0}" != 1 ]; then
  echo "== build image fyno/webhook:$TAG"
  docker build -q -t "fyno/webhook:$TAG" -t fyno/webhook:latest .
fi

if [ "${SKIP_BOOTSTRAP:-0}" != 1 ]; then
  # needs cluster-admin: namespace, secrets (created once, never overwritten), Jenkins rights
  echo "== namespace, secrets, Jenkins rights"
  kubectl get ns fyno >/dev/null 2>&1 || kubectl create ns fyno
  if ! kubectl -n fyno get secret fyno-secrets >/dev/null 2>&1; then
    kubectl -n fyno create secret generic fyno-secrets \
      --from-literal=DB_PASSWORD="$(openssl rand -hex 24)" \
      --from-literal=SECRET_KEY="$(openssl rand -base64 48 | tr -d '\n')"
    echo "   created fyno-secrets"
  fi
  kubectl apply -f deploy/k8s/jenkins-rbac.yaml
fi

echo "== apply manifests (image fyno/webhook:$TAG)"
sed -e "s/IMAGE_TAG/$TAG/" -e "s/FYNO_RULE/$RULE/" deploy/k8s/fyno.yaml | kubectl apply -f -

echo "== wait for rollout"
kubectl -n fyno rollout status sts/fyno-postgres --timeout=180s
kubectl -n fyno rollout status deploy/fyno-api --timeout=240s

echo "== done: https://$HOST/login"
