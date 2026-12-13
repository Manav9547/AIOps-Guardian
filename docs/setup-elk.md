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

## Kibana

<http://localhost:5601> → **Discover**, data view **app-logs** (created by
the playbook, id `app-logs`, pattern `app-logs-*`, time field `@timestamp`).
Started by hand instead: **Create data view** with those values.
Commit 31 imports a ready-made dashboard.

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
