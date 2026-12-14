# Local cluster with Ansible

One command builds the local platform:

```bash
DOCKER_USER=<dockerhub-user> ansible-playbook ansible/site.yml    # from the repository root
```

It runs these roles in order:

| Role | Commit | Does |
|---|---|---|
| `minikube` | 18 | Installs the pinned `minikube`, `kubectl` and `helm` into `~/.local/bin`, starts Minikube (Docker driver, 4 CPUs, 8 GB, Kubernetes v1.31.0) with the **metrics-server** addon, and waits until `kubectl top nodes` shows live CPU and memory |
| `vault` | 23 | Installs Vault in dev mode in namespace `vault` and seeds it with the DB password, admin token and Docker Hub credentials; enables Kubernetes auth and a Jenkins AppRole. See [setup-vault.md](setup-vault.md) |
| `app` | 22 | Creates the namespaces `booking`, `guardian`, `monitoring` and `vault`, does the **first install** of the booking release, and checks `/health` (section 5) |
| `monitoring` | 29 | Installs Prometheus (Helm chart, namespace `monitoring`) that scrapes cAdvisor and pods annotated `prometheus.io/scrape`, keeps **6 h**, and waits until the cAdvisor target is up. Skip it with `--skip-tags monitoring`. See [setup-monitoring.md](setup-monitoring.md) |
| `elk` | 27 | Starts Elasticsearch, Logstash and Kibana with Docker Compose on this machine (about 3 GB), waits until Kibana answers, and creates the `app-logs-*` data view. Skip it with `--skip-tags elk`. See [setup-elk.md](setup-elk.md) |

It needs no sudo, and running it again is safe: a running cluster and an
installed release are left alone.

## 1. Requirements

| Need | Check |
|---|---|
| Docker, usable without sudo | `docker info` works |
| 4 CPUs, 8 GB for the cluster **plus** ~1 GB for the rest (Jenkins, ELK later on want more) | `nproc`, `free -g` |
| Ansible core 2.17 (needs Python 3.10+) | `ansible --version` |

On a VM, give it at least **12 GB RAM and 6 CPUs** (VirtualBox: power off →
Settings → System). The playbook stops with a clear message if the machine is
too small.

## 2. Install Ansible

Ansible core 2.17 needs Python 3.10 or newer on the machine running it.

**Ubuntu 20.04** (system Python 3.8 is too old). `uv` fetches its own Python
3.11 into your home directory, no sudo:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env          # or open a new terminal
uv tool install --python 3.11 'ansible-core==2.17.*'
ansible --version                # ansible [core 2.17.x]
```

**Ubuntu 22.04 / 24.04**: `sudo apt install -y pipx && pipx install 'ansible-core==2.17.*'`

**macOS**: `brew install pipx && pipx install 'ansible-core==2.17.*'`

Only `ansible-core` is needed: the playbook uses built-in modules only.

## 3. Run it

```bash
cd ~/AIOps-Guardian
DOCKER_USER=<dockerhub-user> ansible-playbook ansible/site.yml
```

`DOCKER_USER` is the Docker Hub account whose `booking-api` images Jenkins
pushes (section 10 of [setup-jenkins.md](setup-jenkins.md)). Add
`export DOCKER_USER=<dockerhub-user>` to `~/.bashrc` to stop typing it.
Only one role: `--tags minikube` or `--tags app`.

The first run downloads about 1 GB (Minikube's node image and Kubernetes) and
takes 5 to 10 minutes. It ends with:

```
TASK [minikube : Cluster is ready]
ok: [localhost] =>
  msg:
  - NAME       CPU(cores)   CPU%   MEMORY(bytes)   MEMORY%
  - minikube   312m         7%     1450Mi          17%
```

If the last lines say `~/.local/bin is not on your PATH yet`, log out and in
again (Ubuntu adds it automatically once the directory exists), or add
`export PATH="$HOME/.local/bin:$PATH"` to `~/.bashrc`.

### Smaller machine

Any default in `ansible/roles/minikube/defaults/main.yml` can be overridden:

```bash
ansible-playbook ansible/site.yml -e minikube_memory_mb=4096
```

That is fine for development, but the load tests and the HPA scaling up to 6
pods need the full 8 GB. Note it in the report if you demo with less.

## 4. Check ("done when" for commit 18)

```bash
minikube status                    # host, kubelet, apiserver: Running
kubectl get nodes                  # minikube   Ready   v1.31.0
minikube addons list | grep metrics-server     # enabled
kubectl top nodes                  # live CPU and memory
helm version --short               # v3.16.4
```

## 5. The app role (commit 22)

On a **first install** (no `booking` release yet) the role:

1. Picks the image: the newest commit on your current branch that has a
   `<DOCKER_USER>/booking-api:<sha>` tag on Docker Hub. Jenkins pushes one for
   every build of `main`, so on an up-to-date `main` that is usually `HEAD`.
   `latest` is never deployed. To choose yourself: `-e app_image_tag=<sha>`.
2. Runs `make deploy-booking` (the same target as the Jenkins deploy stage),
   with `DEPLOY_BY=ansible` and the context pinned to `minikube`.
3. Checks that `/health` answers 200.

It ends with:

```
TASK [app : Booking API is up]
ok: [localhost] =>
    msg:
    - Installed <user>/booking-api:9b51b3f21f37
    - 'App:         http://192.168.49.2:30080'
    - 'Chaos panel: http://192.168.49.2:30080/chaos'
```

If the release **already exists**, the role leaves it alone, because Jenkins
deploys every push to `main` from then on. It still checks `/health`. To
deploy again anyway: `-e app_redeploy=true`.

Check ("done when" for commit 22: a fresh machine gets a running app):

```bash
kubectl get ns booking guardian monitoring vault
kubectl -n booking get pods,hpa          # 2 booking-api pods, booking-postgres-0, HPA 2..6
curl http://$(minikube ip):30080/health  # {"status":"ok","db":"ok"}
```

## Everyday use

| Task | Command |
|---|---|
| Stop the cluster (keeps everything) | `minikube stop` |
| Start it again | `ansible-playbook ansible/site.yml` (or `minikube start`) |
| Change CPUs or memory | `minikube delete`, then run the playbook again |
| Throw it away completely | `minikube delete` |
| Reinstall the app from scratch | see "Start the app from scratch" below |

### Start the app from scratch

Minikube's storage keeps Postgres's files on the node even after the volume
and namespace are deleted, and a new install would reuse them with a new,
non-matching password. So remove the data too:

```bash
helm uninstall booking -n booking
kubectl delete namespace booking
minikube ssh -- sudo rm -rf /tmp/hostpath-provisioner/booking
DOCKER_USER=<dockerhub-user> ansible-playbook ansible/site.yml --tags app
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ansible-core requires Python 3.10` / `SyntaxError` on start | Ansible installed with the old system Python | Install with `uv` or `pipx` (step 2) |
| `Ansible requires the locale encoding to be UTF-8; Detected ISO8859-1` | System locale without `.UTF-8` (e.g. `LANG=en_IN`) | `echo 'export LANG=en_IN.UTF-8 LC_ALL=en_IN.UTF-8' >> ~/.bashrc && source ~/.bashrc` (use your own language; `locale -a` lists them) |
| `docker info failed: permission denied` | User not in the docker group | `sudo usermod -aG docker $USER`, log out and in |
| `Minikube is set to 4 CPUs and 8192 MB ... but this machine has` | VM too small | Give the VM more, or `-e minikube_memory_mb=4096` |
| Message that the cluster kept its old size | A cluster from an earlier run exists | `minikube delete`, run the playbook again |
| `kubectl top nodes`: `metrics not available yet` after the retries | metrics-server slow on a busy machine | Run the playbook again; it only waits, nothing is redone |
| `minikube start` fails with `PROVIDER_DOCKER_NOT_RUNNING` | Docker stopped | `sudo systemctl start docker` |
| `Connection failure: The read operation timed out` on an install task | Slow network (tasks already retry 3 times) | Run the playbook again |
| `Set the Docker Hub account whose booking-api images to deploy` | `DOCKER_USER` not set | `DOCKER_USER=<user> ansible-playbook ansible/site.yml` |
| `None of the last 30 commits on this branch has an image` | Jenkins has not pushed an image for this branch's recent commits | Let Jenkins build `main` once, or `-e app_image_tag=<a tag from Docker Hub>` |
| `deploy-booking` fails with `context deadline exceeded`; pods in `CrashLoopBackOff`; Postgres log says `password authentication failed for user "booking"` | Old Postgres data reused after deleting the namespace | "Start the app from scratch" above |
| `cannot read the HPA floor, not deploying` | Cluster not reachable | `minikube status`; run the playbook again (it starts the cluster) |
