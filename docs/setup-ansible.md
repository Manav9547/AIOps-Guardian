# Local cluster with Ansible

One command builds the local platform:

```bash
ansible-playbook ansible/site.yml      # from the repository root
```

For now (commit 18) that installs the pinned `minikube`, `kubectl` and `helm`
into `~/.local/bin`, starts Minikube (Docker driver, 4 CPUs, 8 GB,
Kubernetes v1.31.0) with the **metrics-server** addon, and waits until
`kubectl top nodes` shows live CPU and memory. Later commits add the app (22),
Vault (23), ELK (27) and monitoring (29) roles to the same playbook.

It needs no sudo, and running it again is safe: a running cluster is left
alone.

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
ansible-playbook ansible/site.yml
```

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

## Everyday use

| Task | Command |
|---|---|
| Stop the cluster (keeps everything) | `minikube stop` |
| Start it again | `ansible-playbook ansible/site.yml` (or `minikube start`) |
| Change CPUs or memory | `minikube delete`, then run the playbook again |
| Throw it away completely | `minikube delete` |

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
