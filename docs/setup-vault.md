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
| Kubernetes auth, role `booking` | service accounts `booking-api` and `default` in namespace `booking` → policy `booking` | Vault Agent (commit 24) |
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

## Jenkins AppRole ids (commit 25)

```bash
kubectl -n vault get secret vault-seed -o jsonpath='{.data.jenkins-role-id}'   | base64 -d; echo
kubectl -n vault get secret vault-seed -o jsonpath='{.data.jenkins-secret-id}' | base64 -d; echo
```

## UI and CLI from the host

```bash
kubectl -n vault port-forward svc/vault 8200:8200
# http://localhost:8200, sign in with the root token:
kubectl -n vault get secret vault-seed -o jsonpath='{.data.root-token}' | base64 -d; echo
```

Commit 25 adds `make vault-forward` for this.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `vault kv get` says `No value found` | Vault restarted (dev mode) | Run the playbook again |
| `SKIPPED secret/jenkins/dockerhub` in the output | No Docker Hub token given yet | Run once with `DOCKERHUB_TOKEN=<token>` |
| Wrong Docker Hub token stored | Typo the first time | Run again with the right `DOCKERHUB_TOKEN`: it replaces the old one |
| Install times out | Slow image download (about 200 MB) | Run the playbook again |
| `Seeding Vault failed: ...` | Vault not ready, or a policy/auth write failed | The message has Vault's error; run again once `kubectl -n vault get pod vault-0` is Ready |
