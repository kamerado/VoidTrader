#!/usr/bin/env bash
# Pull-based auto-deploy for a VoidTrader server.
#
# Run it on the server, from a systemd timer (see install-autodeploy.sh) or by hand. Each
# run fetches the deploy branch; if it moved, and GitHub CI passed on the new commit, it
# checks the commit out, rebuilds the stack and waits for the backend to report healthy.
# If the new version doesn't come up, it goes back to the previous commit and never tries
# the failed one again.
#
# The server only makes outbound requests (git fetch, the GitHub API), so nothing needs to
# be opened to the internet and GitHub holds no credentials for the server.
#
#   deploy/autodeploy.sh            deploy if there is something new
#   deploy/autodeploy.sh --dry-run  say what would happen, change nothing
#
# Settings (environment, or /etc/default/voidtrader-deploy when run by systemd):
#   VT_DEPLOY_BRANCH          branch to follow                         (demo)
#   VT_DEPLOY_REQUIRE_CI      only deploy commits whose CI passed      (true)
#   VT_DEPLOY_HEALTH_TIMEOUT  seconds to wait for a healthy backend    (300)
#   VT_DEPLOY_GITHUB_TOKEN    optional; raises the GitHub API limit, needed for private repos
#   VT_DEPLOY_COMPOSE_FILES   compose files, space separated  (docker-compose.yml docker-compose.demo.yml)
set -euo pipefail

BRANCH="${VT_DEPLOY_BRANCH:-demo}"
REQUIRE_CI="${VT_DEPLOY_REQUIRE_CI:-true}"
HEALTH_TIMEOUT="${VT_DEPLOY_HEALTH_TIMEOUT:-300}"
DRY_RUN=false
[ "${1:-}" = "--dry-run" ] && DRY_RUN=true

cd "$(dirname "$(readlink -f "$0")")/.."
COMPOSE=(docker compose)
for f in ${VT_DEPLOY_COMPOSE_FILES:-docker-compose.yml docker-compose.demo.yml}; do
  COMPOSE+=(-f "$f")
done
STATE=.deploy
mkdir -p "$STATE"
touch "$STATE/failed"

log() { echo "$(date -u +%FT%TZ) $*"; }

exec 9>"$STATE/lock"
if ! flock -n 9; then
  log "another deploy is still running"
  exit 0
fi

# GitHub CI result for a commit: success, pending or failure.
ci_state() {
  local repo auth=()
  repo=$(git remote get-url origin | sed -E 's#\.git$##; s#^.*github\.com[:/]##')
  if [ -n "${VT_DEPLOY_GITHUB_TOKEN:-}" ]; then
    auth=(-H "Authorization: Bearer $VT_DEPLOY_GITHUB_TOKEN")
  fi
  curl -fsS --max-time 20 "${auth[@]}" -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/$repo/commits/$1/check-runs?per_page=100" |
    python3 -c '
import json, sys
runs = json.load(sys.stdin)["check_runs"]
if not runs or any(r["status"] != "completed" for r in runs):
    print("pending")
elif all(r["conclusion"] in ("success", "skipped", "neutral") for r in runs):
    print("success")
else:
    print("failure")
'
}

backend_healthy() {
  local id
  id=$("${COMPOSE[@]}" ps -q backend 2>/dev/null) || return 1
  [ -n "$id" ] && [ "$(docker inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null)" = healthy ]
}

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT))
  while [ "$SECONDS" -lt "$deadline" ]; do
    backend_healthy && return 0
    sleep 5
  done
  return 1
}

bring_up() {
  "${COMPOSE[@]}" up --build -d --remove-orphans && wait_healthy
}

git fetch --quiet origin "$BRANCH"
target=$(git rev-parse FETCH_HEAD)
current=$(git rev-parse HEAD)
short=${target:0:7}

if [ "$target" = "$current" ]; then
  $DRY_RUN && log "up to date at $short"
  exit 0
fi
if grep -qx "$target" "$STATE/failed"; then
  $DRY_RUN && log "$short failed before; skipping it until $BRANCH moves on"
  exit 0
fi

if [ "$REQUIRE_CI" = true ]; then
  if ! state=$(ci_state "$target"); then
    log "$short: could not get the CI result from GitHub"
    exit 1
  fi
  case "$state" in
    pending)
      log "$short: waiting for CI"
      exit 0
      ;;
    failure)
      log "$short: CI failed, not deploying it"
      $DRY_RUN || echo "$target" >>"$STATE/failed"
      exit 0
      ;;
  esac
fi

if ! git diff --quiet HEAD --; then
  log "files tracked by git were changed on this server; not deploying (see: git status)"
  exit 1
fi

subject=$(git log -1 --format=%s "$target")
if $DRY_RUN; then
  log "would deploy $short: $subject (currently ${current:0:7})"
  exit 0
fi

log "deploying $short: $subject"
git -c advice.detachedHead=false checkout --quiet --detach "$target"
if bring_up; then
  docker image prune -f >/dev/null || true
  log "$short is live"
  exit 0
fi

log "$short did not come up healthy; going back to ${current:0:7}"
"${COMPOSE[@]}" logs --tail 40 backend || true
echo "$target" >>"$STATE/failed"
git -c advice.detachedHead=false checkout --quiet --detach "$current"
if bring_up; then
  log "rolled back to ${current:0:7}"
else
  log "ROLLBACK FAILED: the site may be down, check the server"
fi
exit 1
