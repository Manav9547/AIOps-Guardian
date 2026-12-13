#!/usr/bin/env bash
# Read fields of a KV v2 secret from Vault with the Jenkins AppRole (commit 25).
#
#   VAULT_ADDR=... VAULT_ROLE_ID=... VAULT_SECRET_ID=... ci/vault-kv.sh jenkins/dockerhub username token
#
# Prints each field's value on its own line, in the order asked. Only needs
# bash, curl and python3 (no Vault CLI on the Jenkins machine). Secrets never
# appear on a command line: the login body and the token header go to curl on
# stdin. The short-lived token is revoked before exiting.
set -euo pipefail

usage() { echo "usage: VAULT_ADDR=... VAULT_ROLE_ID=... VAULT_SECRET_ID=... $0 <path under secret/> <field>..." >&2; exit 2; }
[ $# -ge 2 ] || usage
: "${VAULT_ADDR:?VAULT_ADDR is not set (Linux: make sets it from the Minikube node IP; macOS/Windows: run make vault-forward and use http://127.0.0.1:8200)}"
: "${VAULT_ROLE_ID:?VAULT_ROLE_ID is not set (Jenkins credential vault-approle)}"
: "${VAULT_SECRET_ID:?VAULT_SECRET_ID is not set (Jenkins credential vault-approle)}"

kv_path=$1; shift
addr=${VAULT_ADDR%/}

# call <method> <path>: prints the response body, fails with Vault's error on non-2xx.
# stdin is the request body, or with TOKEN set, the token header (curl -H @-).
call() {
  local method=$1 path=$2 out code
  if [ -n "${TOKEN:-}" ]; then
    out=$(printf 'X-Vault-Token: %s\n' "$TOKEN" \
          | curl -sS --max-time 15 -X "$method" -H @- -w '\n%{http_code}' "$addr/v1/$path") || {
      echo "vault-kv: cannot reach Vault at $addr" >&2; return 1; }
  else
    out=$(curl -sS --max-time 15 -X "$method" --data-binary @- -w '\n%{http_code}' "$addr/v1/$path") || {
      echo "vault-kv: cannot reach Vault at $addr" >&2; return 1; }
  fi
  code=${out##*$'\n'}; out=${out%$'\n'*}
  if [ "${code:0:1}" != 2 ]; then
    echo "vault-kv: $method /v1/$path -> HTTP $code: $(printf '%s' "$out" | python3 -c 'import json,sys
try: print("; ".join(json.load(sys.stdin).get("errors") or ["(no detail)"]))
except Exception: print("(no detail)")')" >&2
    return 1
  fi
  printf '%s' "$out"
}

login=$(printf '{"role_id":"%s","secret_id":"%s"}' "$VAULT_ROLE_ID" "$VAULT_SECRET_ID" \
        | call POST auth/approle/login)
TOKEN=$(printf '%s' "$login" | python3 -c 'import json,sys; print(json.load(sys.stdin)["auth"]["client_token"])')
trap 'call POST auth/token/revoke-self >/dev/null 2>&1 || true' EXIT

secret=$(call GET "secret/data/$kv_path")
printf '%s' "$secret" | KV_PATH=$kv_path python3 -c '
import json, os, sys
data = json.load(sys.stdin)["data"]["data"]
missing = [f for f in sys.argv[1:] if not data.get(f)]
if missing:
    sys.exit("vault-kv: secret/%s has no value for: %s" % (os.environ["KV_PATH"], ", ".join(missing)))
for f in sys.argv[1:]:
    print(data[f])
' "$@"
