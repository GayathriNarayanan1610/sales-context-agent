#!/usr/bin/env bash
# Build and push the app and web images, then roll every Cloud Run service (and the watcher
# job, if Terraform created it) to them. Used by `make deploy` and .github/workflows/deploy.yml.
#
#   PROJECT_ID=... REGION=... [GOOGLE_CLIENT_ID=...] [API_URL=...] infra/scripts/deploy.sh [--push-only]
#
# --push-only builds and pushes without touching Cloud Run: the first, bootstrap push, before
# `terraform apply` has created the services (use TAG=bootstrap, the Terraform default).
set -euo pipefail

: "${PROJECT_ID:?set PROJECT_ID}"
: "${REGION:?set REGION}"
# Cloud Run URLs are deterministic: https://<service>-<project number>.<region>.run.app
if [[ -z "${API_URL:-}" ]]; then
  NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
  API_URL="https://sca-api-${NUMBER}.${REGION}.run.app"
fi
GOOGLE_CLIENT_ID="${GOOGLE_CLIENT_ID:-}"
TAG="${TAG:-$(git rev-parse --short=12 HEAD)}"
REGISTRY="${REGION}-docker.pkg.dev/${PROJECT_ID}/sca"
APP="${REGISTRY}/app:${TAG}"
WEB="${REGISTRY}/web:${TAG}"

gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet

echo "==> building ${APP}"
docker build -t "${APP}" .
echo "==> building ${WEB} (API ${API_URL})"
docker build -t "${WEB}" \
  --build-arg VITE_API_URL="${API_URL}" \
  --build-arg VITE_GOOGLE_CLIENT_ID="${GOOGLE_CLIENT_ID}" \
  web
docker push "${APP}"
docker push "${WEB}"

if [[ "${1:-}" == "--push-only" ]]; then
  echo "pushed ${TAG}; now run terraform apply"
  exit 0
fi

# Agents first, so the API and worker never call an older agent contract
for svc in sca-email-agent sca-risk-agent sca-api sca-worker sca-mcp; do
  echo "==> ${svc}"
  gcloud run services update "${svc}" --project "${PROJECT_ID}" --region "${REGION}" \
    --image "${APP}" --quiet
done
gcloud run services update sca-web --project "${PROJECT_ID}" --region "${REGION}" \
  --image "${WEB}" --quiet

if gcloud run jobs describe sca-watcher --project "${PROJECT_ID}" --region "${REGION}" \
  >/dev/null 2>&1; then
  gcloud run jobs update sca-watcher --project "${PROJECT_ID}" --region "${REGION}" \
    --image "${APP}" --quiet
fi

echo "deployed ${TAG}"
