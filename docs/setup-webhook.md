# GitHub webhook to a local Jenkins (smee.io)

Every push to `main` starts the `aiops-guardian` Jenkins job within seconds,
with no manual click. This page sets that up. Do [setup-jenkins.md](setup-jenkins.md)
first: the job must exist and have built once.

## How it works

GitHub cannot reach a Jenkins on `localhost`. [smee.io](https://smee.io) is a
public relay. GitHub posts each push event to a smee channel URL, and a small
client on your machine (`smee`) holds an outgoing connection open to that
channel and forwards every event to Jenkins.

```
git push ──► GitHub ──webhook──► https://smee.io/<channel>
                                        │  (outgoing connection, no open ports)
                                        ▼
                               smee client on your machine
                                        │  POST
                                        ▼
                  http://127.0.0.1:8080/github-webhook/  (Jenkins GitHub plugin)
                                        │
                                        ▼
            job "aiops-guardian" (githubPush trigger) polls Git, sees the
            new commit on main, starts a build
```

The `githubPush()` trigger in the `Jenkinsfile` makes the job listen. The
event only tells Jenkins to check Git: it builds a commit only if Git really
has it on `main`. A fake event sent to the channel can make Jenkins look, but
never makes it build code that is not on GitHub.

**Each member** runs their own Jenkins, so each needs their **own smee
channel** and their **own webhook** on the repo. Only the repo owner (or an
admin) can add webhooks, so the owner adds one per member (step 3).

## 1. Create a smee channel

Open <https://smee.new>. It redirects to a new channel such as
`https://smee.io/AbC123xYz`. Keep that page open: it lists every event the
channel receives, which helps with debugging. Note the URL; it is used in
steps 2 and 3.

The URL is unguessable but not secret (anyone who has it can read the events
sent to it). That is fine for this public repo. Do not post it publicly.

## 2. Run the smee client

The client needs Node.js 20 or newer. Ubuntu 20.04/22.04's own `nodejs`
package is too old, so use NodeSource:

```bash
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt install -y nodejs
node --version                 # v22.x
sudo npm install -g smee-client
command -v smee                # /usr/bin/smee
```

macOS: `brew install node && npm install -g smee-client`.
Windows: run the Linux steps inside the same WSL2 Ubuntu as Jenkins.

**Try it in the foreground first** (replace the channel URL):

```bash
smee --url https://smee.io/AbC123xYz --target http://127.0.0.1:8080/github-webhook/
# Forwarding https://smee.io/AbC123xYz to http://127.0.0.1:8080/github-webhook/
# Connected https://smee.io/AbC123xYz
```

Stop it with Ctrl+C once the end-to-end test in step 5 works, then install it
as a service.

**Run it as a service** so it survives reboots (Linux and WSL2 with systemd):

```bash
SMEE_URL=https://smee.io/AbC123xYz          # your channel
sudo tee /etc/systemd/system/smee.service > /dev/null <<EOF
[Unit]
Description=smee.io relay: GitHub webhooks -> local Jenkins
After=network-online.target jenkins.service
Wants=network-online.target

[Service]
ExecStart=$(command -v smee) --url ${SMEE_URL} --target http://127.0.0.1:8080/github-webhook/
Restart=always
RestartSec=5
DynamicUser=yes

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now smee
systemctl is-active smee               # active
journalctl -u smee -n 5 --no-pager     # "Connected https://smee.io/..."
```

macOS has no systemd: keep it running in a terminal tab, or use
`brew services` with a small launchd plist if you want it permanent.

## 3. Add the webhook on GitHub (repo owner)

On <https://github.com/Manav9547/AIOps-Guardian> go to **Settings → Webhooks → Add webhook**:

| Field | Value |
|---|---|
| Payload URL | the member's smee channel URL, e.g. `https://smee.io/AbC123xYz` |
| Content type | `application/json` |
| Secret | leave empty |
| SSL verification | Enable |
| Which events | **Just the push event** |
| Active | ticked |

**Add webhook.** GitHub sends a `ping` straight away. It shows on the smee
page, and under the webhook's **Recent Deliveries** with a green tick
(smee answers 200).

Repeat with the other member's channel URL so both Jenkins instances get pushes.

## 4. Make sure the job listens

The `githubPush()` trigger in the `Jenkinsfile` is only registered on the job
after a build has read that `Jenkinsfile`. So after this commit is merged,
click **Build Now** once.

Check: open the job → **Configure → Triggers**. **GitHub hook trigger for
GITScm polling** must be ticked (greyed out is fine: it comes from the
Jenkinsfile). The job's left menu now also has **GitHub Hook Log**.

The job's **Repository URL** must be exactly
`https://github.com/Manav9547/AIOps-Guardian.git`: the plugin matches
incoming events to jobs by this URL.

## 5. End-to-end test

Push a one-line change to `main` (through a PR as usual, or a small commit),
then watch:

1. **GitHub** → Settings → Webhooks → your webhook → **Recent Deliveries**: a
   `push` event with response **200**.
2. **smee page**: the same `push` event.
3. `journalctl -u smee -f` (or the foreground client): `POST http://127.0.0.1:8080/github-webhook/ - 200`.
4. **Jenkins** → job → **GitHub Hook Log**: `Changes found`, and a new build
   starts within a few seconds, with **Started by GitHub push by &lt;user&gt;**
   at the top of its Console Output.

That is the "done when" for commit 16. Checkpoint 2 then pushes a one-line
change and checks that the new image tag is on Docker Hub within about 5 minutes.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Recent Deliveries shows an error, smee page empty | Wrong Payload URL | Copy the channel URL again from the smee page |
| Event on the smee page, nothing in Jenkins | smee client not running or wrong target | `systemctl status smee`; target must end in `/github-webhook/` (with the trailing slash) |
| smee log shows `403` or `404` from Jenkins | GitHub plugin missing, or Jenkins on another port | Install the **GitHub** plugin; use the real port in `--target` |
| smee log shows `200`, but no build starts | Job has not built since the trigger was added, or the repo URL does not match | Step 4: Build Now once; check the Repository URL |
| GitHub Hook Log says `No changes` | The pushed commit is not on `main` (PR branch) | Expected: only `main` builds. Merging the PR builds |
| `smee: command not found` in the service | npm installed it elsewhere | `command -v smee`, put that path in `ExecStart`, then `sudo systemctl daemon-reload && sudo systemctl restart smee` |
| `SyntaxError` or `Unsupported engine` from smee | Node too old | Step 2: Node 20+ from NodeSource |
| Client keeps reconnecting / cannot reach smee.io | Network blocks smee.io (e.g. campus firewall) | Use the fallback below |

## Fallback: poll every minute

If smee.io is blocked on your network (the guide's fallback for commit 16),
switch the trigger in the `Jenkinsfile`:

```groovy
triggers {
    pollSCM('* * * * *')     // instead of githubPush()
}
```

Jenkins then checks GitHub once a minute and builds new commits on `main`, so
a push starts a build within about a minute instead of seconds. Note the
change, and the reason, in the report.
