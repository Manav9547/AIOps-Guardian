#!/usr/bin/env bash
# Switch a fault in the booking-api pods (commit 43), for the demo scenarios.
#
#   demo/fault.sh cpu_hog on one      # one pod, like a click in the chaos panel
#   demo/fault.sh slow_db on all      # every pod
#   demo/fault.sh all off             # every fault off in every pod
#   demo/fault.sh state               # faults, cache mode and search slots per pod
#   demo/fault.sh cache off           # cache mode for /search, every pod
#   demo/fault.sh slots 5             # /search slots, every pod (chart default 5)
#
# Faults live in each pod's memory, so the script calls each pod's own /admin
# API from inside the pod (kubectl exec), with the admin token from the
# booking-secrets Secret. Needs kubectl access to namespace booking.
set -euo pipefail

NS=${NAMESPACE:-booking}
usage() { sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

# Running booking-api pods that are not being deleted, oldest first.
mapfile -t PODS < <(kubectl -n "$NS" get pods -l app.kubernetes.io/name=booking-api \
  --sort-by=.metadata.creationTimestamp -o json | python3 -c '
import json, sys
for p in json.load(sys.stdin)["items"]:
    if p["status"].get("phase") == "Running" and not p["metadata"].get("deletionTimestamp"):
        print(p["metadata"]["name"])')
[ ${#PODS[@]} -gt 0 ] || { echo "no running booking-api pods in $NS" >&2; exit 1; }
TOKEN=$(kubectl -n "$NS" get secret booking-secrets -o jsonpath='{.data.admin-token}' | base64 -d)

admin() {  # pod method path [json body]
  kubectl -n "$NS" exec "$1" -c booking-api -- python -c '
import sys, urllib.request
method, path, body, token = sys.argv[1:5]
req = urllib.request.Request("http://127.0.0.1:8000" + path, method=method, data=body.encode() or None,
                             headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
print(urllib.request.urlopen(req, timeout=5).read().decode())' "$2" "$3" "${4:-}" "$TOKEN"
}

case "${1:-}" in
  state)
    for p in "${PODS[@]}"; do
      admin "$p" GET /admin/state | python3 -c '
import json, sys
s = json.load(sys.stdin)
on = [k for k, v in s["faults"].items() if v] or ["none"]
print(sys.argv[1], "faults:", ",".join(on), "| search:", json.dumps(s["search"]))' "$p"
    done ;;
  cpu_hog|memory_leak|slow_db|all)
    case "${2:-}" in on) enabled=true ;; off) enabled=false ;; *) usage ;; esac
    [ "${3:-all}" = one ] && PODS=("${PODS[0]}")
    names=("$1"); [ "$1" = all ] && names=(cpu_hog memory_leak slow_db)
    for p in "${PODS[@]}"; do
      for n in "${names[@]}"; do
        echo "$p $n=$enabled: $(admin "$p" POST "/admin/fault/$n" "{\"enabled\": $enabled}")"
      done
    done ;;
  cache)
    case "${2:-}" in on) enabled=true ;; off) enabled=false ;; *) usage ;; esac
    for p in "${PODS[@]}"; do
      echo "$p cache=$enabled: $(admin "$p" PUT /admin/cache-mode "{\"enabled\": $enabled}")"
    done ;;
  slots)
    [[ "${2:-}" =~ ^[0-9]+$ ]] || usage
    for p in "${PODS[@]}"; do
      echo "$p slots=$2: $(admin "$p" PUT /admin/search-slots "{\"slots\": $2}")"
    done ;;
  *) usage ;;
esac
