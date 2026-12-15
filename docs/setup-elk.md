# ELK: logs from the cluster to Kibana

Elasticsearch, Logstash and Kibana **8.15.3** run with Docker Compose on the
laptop, outside Minikube: single node, security off.

```
booking / guardian pods ──► Filebeat DaemonSet (commit 28)
                                  │ Beats, host.minikube.internal:5044
                                  ▼
                      Logstash (elk/logstash/pipeline.conf)
                         parses the app's JSON lines
                                  │
                                  ▼
               Elasticsearch, index app-logs-YYYY.MM.dd ◄── Kibana :5601
```

| Service | Address | Notes |
|---|---|---|
| Elasticsearch | `http://localhost:9200` | heap 1 GB, data in the `aiops-elk_esdata` volume |
| Logstash | Beats on port `5044` (all interfaces), API on `localhost:9600` | heap 512 MB |
| Kibana | `http://localhost:5601` | |

Only the Beats port is reachable from outside the laptop, because Minikube's
pods reach the host on Minikube's own Docker network. Elasticsearch and Kibana
listen on `127.0.0.1` only. To keep 5044 off the LAN while you are not
shipping logs: `LOGSTASH_BIND=127.0.0.1`.

## Memory

About **3 GB** in total (Elasticsearch about 1.5 GB, Logstash about 0.8 GB,
Kibana about 0.7 GB), on top of Minikube and Jenkins. On a VM, give it
**10 GB** before running everything together, or stop ELK while you work on
something else (`stop` keeps the logs).

## Start, stop, check

The Ansible playbook starts it (role `elk`, commit 27), waits until Kibana
answers, and creates the Kibana data view `app-logs-*`:

```bash
ansible-playbook ansible/site.yml --tags elk         # only ELK
ansible-playbook ansible/site.yml --skip-tags elk    # everything except ELK
```

Before a cold start it checks that about 2.8 GB of memory is available, and
stops with a message if not (`-e elk_min_available_mb=0` starts it anyway).
The first start takes 2 to 4 minutes.

By hand, from the repository root, with `docker compose` (plugin) or
`docker-compose` (standalone), whichever you have:

```bash
docker compose -f elk/docker-compose.yml up -d --wait      # about 1 to 2 min; first time also downloads about 2.5 GB
docker compose -f elk/docker-compose.yml ps                # all three "healthy"
docker compose -f elk/docker-compose.yml stop              # free the memory, keep the logs
docker compose -f elk/docker-compose.yml down -v           # remove everything, logs included
```

Checks ("done when" for commit 26):

```bash
curl -s localhost:9200/_nodes/jvm | grep -o '"heap_max_in_bytes":[0-9]*'   # 1073741824 = 1 GB
docker compose -f elk/docker-compose.yml logs logstash | grep 'Starting input listener'
#   ... Starting input listener {:address=>"0.0.0.0:5044", ...}             Beats input on 5044
curl -s 'localhost:9200/_cat/indices/app-logs-*?v'                      # once logs arrive
```

## Test without the cluster

A Filebeat container on the laptop sends two sample lines, one app JSON line
and one plain line, the way the DaemonSet will:

```bash
mkdir -p /tmp/elk-test
cat > /tmp/elk-test/app.log <<'EOF'
{"time": "2026-12-13T12:00:00.000Z", "level": "info", "component": "booking-api", "logger": "app.access", "message": "GET /search 200", "request_id": "test-1"}
plain line from some other program
EOF
cat > /tmp/elk-test/filebeat.yml <<'EOF'
filebeat.inputs:
  - type: filestream
    id: elk-test
    paths: ["/test/app.log"]
output.logstash:
  hosts: ["127.0.0.1:5044"]
EOF
docker run --rm -d --name elk-test-filebeat --network host --user root \
  -v /tmp/elk-test:/test:ro \
  -v /tmp/elk-test/filebeat.yml:/usr/share/filebeat/filebeat.yml:ro \
  docker.elastic.co/beats/filebeat:8.15.3 -e --strict.perms=false
sleep 20
curl -s 'localhost:9200/app-logs-*/_search?q=request_id:test-1&pretty' | grep -E '"(level|component|message|@timestamp)"'
docker stop elk-test-filebeat
```

The search shows `"level" : "INFO"`, `"component" : "booking-api"`, the app's
`message`, and `@timestamp` = the app's `time`. The plain line is stored as
it is, with the tag `not_json`. Start with a fresh `/tmp/elk-test` folder to
send the lines again (Filebeat remembers what it has sent from a file).

## Reachable from Minikube?

Filebeat in the cluster uses `host.minikube.internal:5044`. Check from a pod
(commit 28 depends on this):

```bash
kubectl run nc-test --rm -i --restart=Never --image=busybox:1.36 -- \
  nc -zv -w 5 host.minikube.internal 5044
# host.minikube.internal (192.168.49.1:5044) open
```

If it is not open: check a host firewall (`sudo ufw status`; allow 5044 from
`192.168.49.0/24`). If it still fails, the guide's fallback is to run
Logstash inside the cluster and keep Elasticsearch and Kibana on the host.

## Filebeat in the cluster (commit 28)

`k8s/filebeat.yaml` runs Filebeat 8.15.3 as a DaemonSet in namespace
`monitoring`. It reads the container logs of namespaces **booking** and
**guardian** only, adds `kubernetes.namespace`, `kubernetes.pod.name` and
`kubernetes.container.name`, and sends every line unchanged to Logstash, which
parses the JSON.

```bash
make filebeat        # kubectl apply -f k8s/filebeat.yaml, waits for the rollout
```

How it is set up, and why:

| Setting | Why |
|---|---|
| Autodiscover (`kubernetes` provider), one `filestream` input per container | Every line carries pod metadata, even right after a Filebeat restart. A plain input with `add_kubernetes_metadata` sent its first batch before the pod cache had loaded, without namespace or pod. |
| `prospector.scanner.symlinks: true` | Every file in `/var/log/containers` is a symlink. Without this, filestream opens no files at all. |
| Mounts `/var/log/containers`, `/var/log/pods`, `/var/lib/docker/containers` | The symlinks lead through `/var/log/pods` to Docker's own log files (Minikube's runtime is Docker). |
| Registry on the node (`/var/lib/filebeat-data`) | A restarted Filebeat continues where it stopped and does not resend old lines. |
| `queue.mem.flush.timeout: 1s` | Lines leave within about a second instead of waiting for a full batch. |

### Checks ("done when" for commit 28)

```bash
# Filebeat is connected and sending, with no failures:
kubectl -n monitoring logs ds/filebeat | grep 'Connection to backoff'   # ... established
kubectl -n monitoring exec ds/filebeat -- curl -s localhost:5066/stats \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["libbeat"]["output"]["events"])'

# A request appears in Elasticsearch within seconds, fields parsed:
U=http://$(minikube ip):30080; RID=check-$(date +%s)
curl -s -o /dev/null "$U/search?origin=delhi" -H "X-Request-ID: $RID"
sleep 5
curl -s "localhost:9200/app-logs-*/_search?q=request_id:$RID&size=1" | python3 -m json.tool \
  | grep -E '"(level|component|endpoint|status|latency_ms|request_id|namespace)"'
```

In Kibana (data view `app-logs-*`), search `request_id : "<RID>"`: one
document per request, with `level`, `endpoint`, `status`, `latency_ms` as
separate fields and `kubernetes.namespace : booking`.

Measured on the 5 GB VM: a request reached Logstash, parsed, in 1.6 to 3.4 s.
Lines from `vault-agent-init` and Postgres are plain text and arrive tagged
`not_json`, as expected. Every `booking-api` line is parsed.

| Symptom | Cause | Fix |
|---|---|---|
| Filebeat log: `Failed to connect to backoff(async(tcp://host.minikube.internal:5044)) ... connection refused` | Logstash not running on the laptop | `docker compose -f elk/docker-compose.yml up -d --wait`. Filebeat keeps the lines and sends them once it connects. |
| `curl localhost:5066/inputs/` shows no `container-...` inputs | No running pods in booking or guardian, or Filebeat cannot list pods | `kubectl -n booking get pods`; `kubectl -n monitoring logs ds/filebeat \| grep -i forbidden` |
| Documents without `kubernetes.namespace` | Old version of `k8s/filebeat.yaml` (without autodiscover) | `make filebeat` with the current file |
| The same lines arrive twice after an upgrade of `k8s/filebeat.yaml` | The input ids changed, so the registry started over | One-off; nothing to fix |

**Memory.** Minikube plus the full ELK stack does not fit on a 5 GB VM: during
testing the VM ran out of memory and rebooted. On a small machine, stop ELK
when you are not working on logs (`docker compose -f elk/docker-compose.yml stop`;
it then also stays stopped across reboots), or give the VM 10 GB or more.

## Kibana

<http://localhost:5601> → **Discover**, data view **app-logs** (created by
the playbook, id `app-logs`, pattern `app-logs-*`, time field `@timestamp`).
Started by hand instead: **Create data view** with those values.
Commit 31 imports a ready-made dashboard.

### Dashboard "Booking API activity" (commit 31)

<http://localhost:5601/app/dashboards#/view/aiops-booking-activity>

| Panel | Shows | Built from |
|---|---|---|
| Requests per endpoint | request count per time bucket, stacked by route | `event : "request"`, split on `endpoint.keyword` |
| Error rate | share of requests answered with 5xx, as a percentage | Lens formula `count(kql='status >= 500') / count()` |
| p95 latency per endpoint | 95th percentile of `latency_ms` per route | `percentile(latency_ms, 95)`, split on `endpoint.keyword` |
| Live log stream | every line from the booking and guardian pods, newest first: level, pod, endpoint, status, latency, message | saved search on `app-logs-*` |

It opens on the last 15 minutes and refreshes every 10 s. The charts use only
the API's access-log lines (`event : "request"`). The log stream shows
everything, including Postgres and `vault-agent-init` lines (tagged
`not_json`).

### Dashboard "Guardian decisions" (commit 50)

<http://localhost:5601/app/dashboards#/view/aiops-guardian-decisions>

The guardian's decision log (`docs/guardian.md`, *Decision log*): what it
diagnosed, how sure it was, whether the classifier or the rules decided, and
what it did about it.

| Panel | Shows | Built from |
|---|---|---|
| Guardian diagnosis over time | decision-log lines per time bucket, stacked by diagnosis: a fault shows as a coloured band from its first `decision` to the return to `normal` | `diagnosis.keyword` |
| Diagnosis confidence | average confidence per time bucket, one line per source, with the classifier's 0.6 threshold as a dashed line | `average(confidence)`, split on `source.keyword` |
| Diagnosis source: ML or rules | share of the lines decided by the classifier (`ml`) or by the rules (`rules`); the rules take over when there is no model, a feature is missing or confidence is below 0.6 (commit 49) | `source.keyword`, 100 % stacked |
| Guardian actions | every action, or would-be action in dry-run, newest first: diagnosis, source, confidence, action, result, dry-run, message | saved search `event : "action"` |

The three charts count the lines with `event` `decision` (the diagnosis
changed), `heartbeat` (every 60 s while it stays the same), `action` and
`skipped`. It opens on the last hour and refreshes every 10 s.

Reading the confidence panel (commit 49, `guardian/classifier.py`): the `ml`
line never drops below 0.6, because below it the rules decide. A model answer
that was not used shows as a `rules` line, and its reason (`model unsure: …`
or `model overruled: …`) is in the decision line's `reason`. The rules always
report 1.0, or 0.5 when a feature is missing. Without a model
(`GUARDIAN_ML=off`, or an image built without `make train`) every line is
`rules`.

**Imported automatically.** The `elk` role imports `elk/kibana/dashboard.ndjson`
right after creating the data view (`ansible/roles/elk/tasks/dashboards.yml`).
It compares each object in the file with Kibana and imports only when one is
missing or different, so running the role again changes nothing, and an
object edited in Kibana is put back to the committed version.

Import by hand (same result):

```bash
curl -X POST 'localhost:5601/api/saved_objects/_import?overwrite=true' \
  -H 'kbn-xsrf: true' --form file=@elk/kibana/dashboard.ndjson
```

**Changing the dashboard.** Edit it in Kibana and save, then export it again
and commit the file. Otherwise the next playbook run puts the old version back.

```bash
curl -s -X POST localhost:5601/api/saved_objects/_export -H 'kbn-xsrf: true' \
  -H 'Content-Type: application/json' -d '{"objects":[
    {"type":"dashboard","id":"aiops-booking-activity"},
    {"type":"lens","id":"aiops-requests-per-endpoint"},
    {"type":"lens","id":"aiops-error-rate"},
    {"type":"lens","id":"aiops-latency"},
    {"type":"search","id":"aiops-live-logs"},
    {"type":"lens","id":"aiops-guardian-diagnosis"},
    {"type":"lens","id":"aiops-guardian-confidence"},
    {"type":"lens","id":"aiops-guardian-source"},
    {"type":"search","id":"aiops-guardian-actions"},
    {"type":"dashboard","id":"aiops-guardian-decisions"}],
    "includeReferencesDeep":false,"excludeExportDetails":true}' \
| python3 -c 'import sys,json
for l in sys.stdin:
    o=json.loads(l); [o.pop(k,None) for k in ("updated_at","created_at","version")]
    print(json.dumps(o,separators=(",",":"),sort_keys=True))' > elk/kibana/dashboard.ndjson
```

(The `python3` step drops the timestamps and version fields that change on
every export, so the git diff shows only real changes.) A new panel needs its
`lens` id added to that list. The data view is not in the file: the role
creates it, with the fixed id `app-logs` that every object refers to.

| Symptom | Fix |
|---|---|
| Panels say "Could not find the data view" | The data view `app-logs` is missing: run the playbook (`--tags elk`) |
| Charts empty, log stream has lines | No `event : "request"` lines in the time range: send some traffic, or widen the time range |
| Everything empty | No logs reached Elasticsearch: see "Filebeat in the cluster" above |
| Role: `Import the dashboard into Kibana` fails | Kibana not ready yet, or the file was hand-edited and is no longer valid ndjson: export it again |

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `up --wait` fails, `elasticsearch` exited with code 137 | Out of memory | Free memory (`minikube stop`, close apps) or give the VM more |
| Playbook: `ELK needs about 2800 MB but only ... MB is available` | Not enough free memory for a cold start | As above, or `--skip-tags elk` |
| Elasticsearch log: `max virtual memory areas vm.max_map_count [65530] is too low` | mmap turned back on | Keep `node.store.allow_mmap=false`, or `sudo sysctl -w vm.max_map_count=262144` |
| Kibana stays `starting` for minutes | Elasticsearch slow to start on a busy machine | Wait; `docker compose -f elk/docker-compose.yml logs kibana` |
| `port is already allocated` on 5044, 9200 or 5601 | Another ELK or service already uses it | `docker ps`, stop the other one |
| No `app-logs-*` index | Nothing has reached Logstash yet | The test above; `docker compose -f elk/docker-compose.yml logs logstash` |
| Many documents tagged `not_json` from the booking pods | The app's lines arrive wrapped or cut (e.g. a Filebeat parser setting) | Look at one in Discover: `message` should be the app's raw JSON line |
| Disk filling up | Daily indices pile up | `curl -X DELETE 'localhost:9200/app-logs-2026.12.01'` (one day), or `down -v` |
