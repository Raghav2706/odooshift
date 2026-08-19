# Deploying OdooShift

OdooShift needs a **VM with Docker**, not a serverless platform. It spawns real
`odoo:*` and `postgres:15` containers to install the migrated module, runs a
pipeline for 40s–15min per job, and writes artifacts to disk. Vercel, Netlify,
Cloudflare Workers and Lambda can do none of those, so a deployment there would
report every job as *unverified* — the one build of this tool that cannot prove
anything.

Target: `zafco.tech` on a small VM.

---

## 1. The box

| | Minimum | Why |
|---|---|---|
| RAM | **4 GB** | the sandbox caps each Odoo container at 2 GB (`ODOOSHIFT_CONTAINER_MEMORY`) and Postgres runs alongside it |
| vCPU | 2 | an Odoo install is CPU-bound for ~40s |
| Disk | **40 GB** | `odoo:19` alone is ~1 GB per version tag, plus job artifacts |
| OS | Ubuntu 24.04 LTS | |

Hetzner CX22 (~€4/mo) or a DigitalOcean 4 GB droplet both fit. **2 GB is not
enough** — the install gets OOM-killed and reports a failure that has nothing to
do with the migration.

Disk grows with every version you support: each `odoo:14`…`odoo:19` image is
pulled on first use.

## 2. DNS

Point an **A record** at the VM's IPv4 (and `AAAA` at its IPv6 if you have one):

```
zafco.tech.        A     <VM_IP>
www.zafco.tech.    CNAME zafco.tech.
```

Wait for propagation before requesting a certificate, or Let's Encrypt will fail
its challenge.

## 3. Install Docker and Python

```bash
sudo apt update && sudo apt install -y python3.12-venv nginx git curl
```

```bash
curl -fsSL https://get.docker.com | sudo sh
```

Verify the daemon before going further — everything depends on it:

```bash
sudo docker run --rm hello-world
```

## 4. Create a service account

The app talks to the Docker daemon, so its user must be in the `docker` group.
**That is equivalent to root on this host**, which is why the app gets its own
unprivileged account and nothing else shares it.

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin odooshift
sudo usermod -aG docker odooshift
```

## 5. Install the app

```bash
sudo -u odooshift git clone <your-repo-url> /home/odooshift/app
```

```bash
sudo -u odooshift python3 -m venv /home/odooshift/app/.venv
```

```bash
sudo -u odooshift /home/odooshift/app/.venv/bin/pip install -r /home/odooshift/app/requirements.txt
```

## 6. Configure

```bash
sudo -u odooshift cp /home/odooshift/app/deploy/.env.production.example /home/odooshift/app/.env
```

Then edit `/home/odooshift/app/.env`. **Three settings are mandatory** — see the
comments in that file for why each one matters:

```
ODOOSHIFT_SECRET_KEY=<paste 64 random chars>
ODOOSHIFT_COOKIE_SECURE=true
ODOOSHIFT_DOCKER_ENABLED=true
```

Generate the secret:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Lock the file down — it holds the session-signing key and any model API key:

```bash
sudo chmod 600 /home/odooshift/app/.env
```

## 7. Run it under systemd

```bash
sudo cp /home/odooshift/app/deploy/odooshift.service /etc/systemd/system/
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now odooshift
```

```bash
sudo systemctl status odooshift --no-pager
```

**The unit runs a single worker on purpose.** The SSE event bus and the
running-job registry are in-process dictionaries, so with two workers a browser
can connect to the worker that is *not* running its job and watch an empty
terminal forever. SQLite would also contend. Do not add `--workers`.

## 8. nginx and TLS

```bash
sudo cp /home/odooshift/app/deploy/nginx.conf /etc/nginx/sites-available/odooshift
```

```bash
sudo ln -sf /etc/nginx/sites-available/odooshift /etc/nginx/sites-enabled/ && sudo rm -f /etc/nginx/sites-enabled/default
```

```bash
sudo nginx -t && sudo systemctl reload nginx
```

Then get a certificate — certbot rewrites the config for TLS in place:

```bash
sudo apt install -y certbot python3-certbot-nginx && sudo certbot --nginx -d zafco.tech -d www.zafco.tech
```

## 9. Verify the deployment, don't assume it

```bash
curl -s https://zafco.tech/api/health
```

Then the part that actually matters — that the *sandbox* works on this host:

```bash
sudo -u odooshift /home/odooshift/app/.venv/bin/python /home/odooshift/app/scripts/doctor.py
```

The Sandbox section must report `[ok]` with a Docker version. If it says "no
usable Docker daemon", the `odooshift` user is not in the `docker` group yet —
group membership only applies to new sessions, so restart the service.

Finally, run a real migration through the UI with the demo fixture and confirm
the report says **verified**, not *unverified*. A green page is not proof; the
install log is.

---

## Before you expose this publicly

**OdooShift executes code that strangers upload.** That is its job, and the
sandbox is built for it — containers get an `internal=True` network with no route
off it, a 2 GB cap, `pids_limit`, `no-new-privileges`, and guaranteed teardown.
The residual risks are resource ones, and they are worth closing:

- **Concurrent-job quota.** `ODOOSHIFT_MAX_ACTIVE_JOBS_PER_USER` (default 2)
  stops one account queueing unlimited installs. Set it to 1 if the box is small.
- **Signup is open.** Anyone can create an account and start installs. If this is
  for ZAFCO rather than the public, put HTTP basic auth in front of it, restrict
  by IP, or add an invite code.
- **Disk fills up.** Every job keeps its upload, original tree, migrated tree,
  report and zip. Delete finished jobs, or add a cron that prunes
  `data/jobs/*` older than N days.
- **Images accumulate.** `docker image prune` occasionally; each Odoo version
  tag is ~1 GB.

## Backups

Everything lives in `/home/odooshift/app/data/`:

- `odooshift.sqlite` — accounts, jobs, findings, and the audit trail
- `jobs/<id>/` — uploads and artifacts
- `.secret_key` — only used if `ODOOSHIFT_SECRET_KEY` is unset (it should be set)

`sqlite3 data/odooshift.sqlite ".backup 'backup.sqlite'"` is safe while running;
copying the file while it is being written is not.

## Updating

```bash
cd /home/odooshift/app && sudo -u odooshift git pull && sudo -u odooshift .venv/bin/pip install -r requirements.txt && sudo systemctl restart odooshift
```

Schema changes are additive and applied on start (`_apply_additive_migrations`).
A **non**-additive change raises on boot rather than guessing — read the error
before forcing anything, and back the database up first.

## Logs

```bash
sudo journalctl -u odooshift -f
```

---

## Alternative: run the app in a container

`deploy/docker-compose.yml` is provided, but read this first. It mounts
`/var/run/docker.sock` so the app can spawn sibling containers, and **a mounted
Docker socket is root on the host**. Running the app under systemd instead keeps
the daemon reachable only by the app's own trusted code, which is why that is the
path documented above. Use compose only if your platform gives you no choice.

The sandbox itself is unaffected either way: it uploads modules with
`put_archive` rather than bind-mounting host paths, so it does not care whether
the caller is containerised.
