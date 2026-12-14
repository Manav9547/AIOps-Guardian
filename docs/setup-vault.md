# Vault (dev mode)

Vault holds every secret of the project. The `vault` role of the Ansible
playbook installs it (chart `hashicorp/vault` 0.28.1, Vault 1.17.2) in
namespace `vault`, in **dev mode**, and seeds it.

```bash
# Once, with the Docker Hub access token Jenkins uses (setup-jenkins.md, section 10):
DOCKER_USER=<dockerhub-user> DOCKERHUB_TOKEN=<token> ansible-playbook ansible/site.yml

# Every other time (also after a Vault restart):
DOCKER_USER=<dockerhub-user> ansible-playbook ansible/site.yml      # or --tags vault
```

The token is passed through the environment, not on the command line, so it is
not stored in your shell history if you type it as `read -rs DOCKERHUB_TOKEN; export DOCKERHUB_TOKEN`.

## What is in it

| Path / object | Contents | Used by |
|---|---|---|
| `secret/booking/db` | `username`, `password` | Booking pods via Vault Agent (commit 24) |
| `secret/booking/admin` | `token` (admin token for `/admin` and `/chaos`) | Same |
| `secret/jenkins/dockerhub` | `username`, `token` | Jenkins push stage (commit 25) |
| Policy `booking` | read `secret/data/booking/*` | |
| Policy `jenkins` | read `secret/data/jenkins/*` | |
| Policy `guardian` | read `secret/data/booking/admin` | |
| Kubernetes auth, role `booking` | service account `booking-api` in namespace `booking` → policy `booking` | Vault Agent in the API pods (commit 24) |
| Kubernetes auth, role `guardian` | service account `guardian` in namespace `guardian` → policy `guardian` (read `secret/booking/admin` only) | Vault Agent in the guardian pod (commit 37, [setup-guardian.md](setup-guardian.md)) |
| AppRole `jenkins` | → policy `jenkins`, tokens live 20 min | Jenkins (commit 25) |

Every policy is read-only. The role checks on each run that the Jenkins
AppRole can log in and **cannot** read `secret/booking/*`.

## Known limitation: dev mode forgets everything

Dev mode keeps Vault's data in memory, so it is **empty after every restart**
of the `vault-0` pod (or of Minikube). Running the playbook again re-seeds it.
The values come from two Kubernetes Secrets that survive the restart:

| Secret | Holds | Why there |
|---|---|---|
| `booking/booking-secrets` | DB password, admin token | Postgres was initialised with this password, so it must never change. On a fresh cluster the vault role creates it before the app's first install, and the booking release adopts it. |
| `vault/vault-seed` | dev root token, Jenkins `role_id` and `secret_id`, Docker Hub username and token | Fixed AppRole ids, so the Jenkins credential stays valid after a re-seed |

Say this in the report: in production Vault would run with persistent
storage and be unsealed, and nothing would be seeded from Kubernetes Secrets.

## Checks ("done when" for commit 23)

```bash
V() { kubectl -n vault exec vault-0 -c vault -- sh -c "VAULT_TOKEN=\$VAULT_DEV_ROOT_TOKEN_ID $*"; }
V vault kv list -mount=secret booking        # admin, db
V vault kv get -mount=secret jenkins/dockerhub
V vault auth list                            # approle/, kubernetes/, token/
V vault read auth/kubernetes/role/booking
V vault read auth/approle/role/jenkins
```

## How the booking pods get their secrets (commit 24)

The booking chart (`vault.enabled: true`, the default) adds Vault Agent to each
API pod as an **init container** (`vault-agent-init`):

1. It logs in to Vault with the pod's service account `booking-api`, through
   the Kubernetes auth role `booking` (no token is stored anywhere).
2. It reads `secret/booking/db` and `secret/booking/admin` and writes them as
   JSON to a shared in-memory volume:
   ```
   /vault/secrets/db     {"password": "...", "username": "booking"}
   /vault/secrets/admin  {"token": "..."}
   ```
3. It exits, and the app starts. `app/vault.py` reads those files. Without them
   (docker compose, tests) it falls back to `POSTGRES_PASSWORD` / `ADMIN_TOKEN`.

So the API pods have **no secret in Git, in their environment variables or in
the pod spec**. It is an init container only (`agent-pre-populate-only`),
because these secrets never change and a long-running sidecar would add its
CPU request to every pod, which would skew the HPA's CPU percentage.

Postgres is the one exception: it still reads its password from the
`booking-secrets` Kubernetes Secret. That keeps the database able to start
while a restarted dev-mode Vault is still empty, and that Secret is the seed
Vault is filled from anyway.

### Checks ("done when" for commit 24)

```bash
P=$(kubectl -n booking get pods -l app.kubernetes.io/name=booking-api -o jsonpath='{.items[0].metadata.name}')
kubectl -n booking get pod $P -o jsonpath='{.spec.serviceAccountName} {.spec.initContainers[*].name}{"\n"}'
#   booking-api vault-agent-init
kubectl -n booking exec $P -c booking-api -- ls /vault/secrets            # admin  db
kubectl -n booking exec $P -c booking-api -- sh -c 'env | grep -ciE "password|admin_token"'   # 0
kubectl -n booking logs $P -c booking-api | grep 'credentials from'       # ... (credentials from vault)
```

The admin token for `/chaos` and `/admin` is now Vault's:

```bash
V() { kubectl -n vault exec vault-0 -c vault -- sh -c "VAULT_TOKEN=\$VAULT_DEV_ROOT_TOKEN_ID $*"; }
V vault kv get -mount=secret -field=token booking/admin
```

### When Vault has restarted

Pods that are already running keep their files and carry on. **New** API pods
(a deploy, an HPA scale-up, a restart) wait in `Init:0/1` until Vault is
seeded again, because `vault-agent-init` cannot read the secrets. Run the
playbook (`ansible-playbook ansible/site.yml --tags vault`), and the waiting pods
start by themselves.

| Symptom | Cause | Fix |
|---|---|---|
| API pods stuck in `Init:0/1` | Vault restarted and is empty (dev mode) | `ansible-playbook ansible/site.yml --tags vault` |
| `kubectl -n booking logs <pod> -c vault-agent-init` shows `permission denied` or `service account name not authorized` | Pod not using service account `booking-api`, or the role was not applied | Check `serviceAccountName`; run the vault role again |
| No `vault-agent-init` in the pod at all | Injector not running, or the pod was created before it was | `kubectl -n vault get pods` (injector must be `1/1`), then `kubectl -n booking rollout restart deploy/booking-api` |
| App log: `secret file /vault/secrets/db is not valid JSON` | Vault template annotation changed | Check the `agent-inject-template-*` annotations in `helm/booking/templates/deployment.yaml` |

## Jenkins (commit 25)

Jenkins holds only the AppRole `jenkins` (credential `vault-approle`) and
reads the Docker Hub login from `secret/jenkins/dockerhub` at build time with
`ci/vault-kv.sh`. Setup: section 10 of [setup-jenkins.md](setup-jenkins.md).

```bash
kubectl -n vault get secret vault-seed -o jsonpath='{.data.jenkins-role-id}'   | base64 -d; echo
kubectl -n vault get secret vault-seed -o jsonpath='{.data.jenkins-secret-id}' | base64 -d; echo
```

## Reaching Vault from the host

| Host | Address | How |
|---|---|---|
| Linux | `http://$(minikube ip):30820` | The vault role makes the Vault Service a NodePort (`vault_nodeport`) |
| macOS / Windows | `http://127.0.0.1:8200` | `make vault-forward` (keep it running): the Minikube IP is not reachable from the host with Docker Desktop |

The UI is at that address. Sign in with the root token:

```bash
kubectl -n vault get secret vault-seed -o jsonpath='{.data.root-token}' | base64 -d; echo
```

A test as Jenkins would do it (prints the Docker Hub user):

```bash
export VAULT_ROLE_ID=$(kubectl -n vault get secret vault-seed -o jsonpath='{.data.jenkins-role-id}' | base64 -d)
export VAULT_SECRET_ID=$(kubectl -n vault get secret vault-seed -o jsonpath='{.data.jenkins-secret-id}' | base64 -d)
make vault-dockerhub-user          # macOS/Windows: add VAULT_ADDR=http://127.0.0.1:8200
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `vault kv get` says `No value found` | Vault restarted (dev mode) | Run the playbook again |
| `SKIPPED secret/jenkins/dockerhub` in the output | No Docker Hub token given yet | Run once with `DOCKERHUB_TOKEN=<token>` |
| Wrong Docker Hub token stored | Typo the first time | Run again with the right `DOCKERHUB_TOKEN`: it replaces the old one |
| Install times out | Slow image download (about 200 MB) | Run the playbook again |
| `Seeding Vault failed: ...` | Vault not ready, or a policy/auth write failed | The message has Vault's error; run again once `kubectl -n vault get pod vault-0` is Ready |
