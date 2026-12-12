# OdooShift

AI-assisted migration of Odoo custom modules across major versions (**14 → 20**),
**verified by installing the migrated module in a real Odoo container**, with an
auditable report of every change.

The pipeline is a deterministic state machine wrapping one non-deterministic step:

```
QUEUED → ANALYZING → TRANSFORMING → VALIDATING ─(pass)→ REPORTING → DONE
                                        │(fail)
                                        ▼
                                SELF_CORRECTING ─(retry < 3)→ TRANSFORMING
                                        │(retry = 3)
                                        ▼
                                 NEEDS_REVIEW → REPORTING → DONE (partial)

any stage ─(unrecoverable)→ FAILED
```

**The sandbox is the only source of truth.** A job may only reach a non-partial
`DONE` if the final `odoo -i <module> --stop-after-init` exits 0. When it can't
run, the result is labelled **unverified** — never "passed".

---

## Quick start

Python 3.11+. Docker is optional but it is what makes the result trustworthy.

```bash
git clone https://github.com/Raghav2706/odooshift.git && cd odooshift
```

```bash
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
```

```bash
pip install -r requirements.txt
```

Check what your machine can actually do before running anything:

```bash
python scripts/doctor.py
```

```bash
uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000>, create a local account, and drop in a zipped
module. A demo module with deliberate v18 breakages ships in
`tests/fixtures/demo_module/` if you want to watch it work first.

Nothing leaves your machine: no telemetry, no upload, no hosted service. An AI
provider is optional and off by default — see [Choosing a
model](#choosing-a-model).

```bash
pytest                     # the full suite
pytest -m "not docker"     # skip the real-container installs
```

---

## Status

| Phase | Scope | State |
|---|---|---|
| 1 | Skeleton, config, models, storage interfaces, job CRUD API, demo fixture | **done** |
| — | Accounts, sessions, per-account isolation | **done** |
| — | Landing page + migration workspace UI (SSE, diffs, report) | **done** |
| 2 | Analyzer (AST + lxml) and the rule registry for all five shipped hops | **done** |
| 3 | Rule-based transformer + domain→expression translator | **done** |
| 4 | AI transformer (Nemotron / Claude), prompt contract, transform cache | **done** |
| 5 | Docker validator + self-correction loop (+ SKIPPED fallback) | **done** |
| 6 | Reporter (diffs, `report.md`, zip) + orchestrator wiring | **done** |

**34 rules** across 14→19, **17 of them with deterministic fixes**. On the demo
fixture (18→19) the rules alone make 17 audited changes across 7 files — with no
AI call. What survives are the judgement calls: `name_get`, `create_multi`,
`_sql_constraints`, and the two JavaScript rules.

**The pipeline runs end to end.** Uploading the demo fixture with **no AI
provider and no Docker** still produces a complete, honest result:

```
status=DONE  validation=SKIPPED  partial=True
findings=48  auto-fixed=40  needs-review=8  changes=17  files=7
artifacts: report=True zip=True
```

**And the sandbox verdict is real.** With Docker present, the migrated module
installs into a genuine `odoo:19` container and exits 0 — `pytest -m docker`
passes. Getting there took two defects the sandbox found and 492 unit tests could
not: a missing Odoo 19 rule, and a bug in this project's own validator.

**A weak model can make things worse, and the pipeline says so.** Wired to
`nemotron-mini` (4B, local Ollama) across every AI-routed finding, the install
*fails* — where rules-only passes. Nothing is reported as verified when that
happens. See [What a real model actually did](#what-a-real-model-actually-did) and
[Verification status](#verification-status).

---

## Version coverage: one major version at a time

Seven versions would be 21 possible source→target pairs. Real Odoo upgrades — and
OpenUpgrade — go **version by version**, so OdooShift plans a migration as a
chain of **adjacent hops**:

```
14 → 15 → 16 → 17 → 18 → 19 → 20
```

Asking for 14 → 20 runs six hops in sequence. That keeps the knowledge base
linear (6 rule files, not 21) and matches how the work is actually done.

All five **shipped** hops (14→15 … 18→19) have rules. `19.0 → 20.0` does not, and
that is deliberate: **Odoo 20 has not been released.** There is no changelog and no
Docker image, so any rules written for it would be invented — and invented
migration rules are worse than none, because they would confidently rewrite
working code for a change that may never happen. Two consequences the API states
rather than hides:

- `GET /api/versions` reports `implemented: false` for `19.0 → 20.0`, and
  `POST /api/jobs` warns when the plan crosses it.
- Targeting Odoo 20 runs to `REPORTING` with `validation_status = SKIPPED` and is
  reported as **unverified**, since the sandbox cannot install a version that
  does not exist.

### Two rule scopes

Most Odoo breakages predate the hop a user asks for, so rules come in two kinds:

| Scope | Fires when | Example |
|---|---|---|
| **hop** | that exact adjacent hop is in the plan | Odoo 17's settings-view restructure |
| **sweep** | the target version is at or past where the replacement landed | `@api.one`, removed in v13 |

The sweep scope exists to prevent a specific class of bug. `attrs=` was removed in
Odoo 17; if that rule were gated on the 16→17 hop, an **18→19** migration would
happily ship a view Odoo 17 already rejected. A sweep keyed to `applies_from=17.0`
fires for any migration landing at 17 or later, which is what correctness
requires.

Coverage is *derived from the registry*, not hardcoded — `implemented_hops()` asks
the KB — so a rule module and the API's coverage claim cannot drift apart. A hop
counts as covered only when a rule **landed at** its target version; an old sweep
staying applicable is inherited baggage, not knowledge about that transition.

---

## Whole-instance upgrade on Odoo.sh

The module pipeline migrates one module's code. Upgrading a running Odoo.sh
instance also means deciding who upgrades each of hundreds of installed modules,
porting the company's own code, and proving afterwards that no data was lost.
`app/upgrade/` does those three things around the one step it cannot do: Odoo.sh
has no public API for its **Upgrade** button, so a person presses it.

**In the browser:** sign in and open `/upgrade`. Enter the production URL,
database, login and API key, optionally attach a zip of the Odoo.sh repository,
and press **Prepare upgrade**. Progress streams live; the plan, migrated code and
baseline download as one zip. After the Odoo.sh upgrade, enter the staging
branch's details and press **Verify staging** for a PASS/FAIL against the
baseline. API keys are used for that one run and never written to disk; nothing
is ever pushed to any GitHub repository. Plain `http://` URLs are refused unless
`ODOOSHIFT_UPGRADE_ALLOW_HTTP=true`; uploads are capped by
`ODOOSHIFT_UPGRADE_MAX_REPO_BYTES` (default 200 MB).

```bash
export ODOO_API_KEY=...          # source (production) API key; read access is enough
```

```bash
python -m app.upgrade prepare --profile zafco --target 18.0 \
    --url https://<instance>.odoo.com --db <database> --login <user> \
    --repo ~/src/<odoo-sh-repo> --check-oca --out upgrade-18
```

That writes, into `upgrade-18/` only:

| File | What it is |
|---|---|
| `UPGRADE_PLAN.md` | every installed module bucketed **odoo / own / oca / vendor** with the reason, OCA port status, vendor list, baseline totals and the Odoo.sh checklist |
| `addons/` | the company's own modules migrated by the pipeline, for a person to review and commit |
| `module_reports/` | the per-module migration report for each of them |
| `baseline.json` | per-company ledger, invoice, bill, order, stock-move and customer totals up to a cutoff |

After the test upgrade on a staging branch:

```bash
export STAGING_ODOO_API_KEY=...
```

```bash
python -m app.upgrade verify --profile zafco --baseline upgrade-18/baseline.json \
    --url https://<staging>.dev.odoo.com --db <staging-db> --login <user> --out upgrade-18
```

`VERIFICATION.md` says PASS only if every total matches (counts exactly, amounts
to 0.01). Add `--source-url/--source-db/--source-login` to mark differences on
records edited on production after the cutoff as *drift* rather than damage.

**Read-only by construction.** The Odoo client exposes no write method and
refuses any `execute_kw` call that is not a read; the repository checkout is only
read; nothing is committed or pushed anywhere. API keys come from environment
variables, never arguments.

**Who upgrades what** is decided from Odoo's own module lists per version
(`app/upgrade/data/`, regenerated by `scripts/refresh_odoo_module_lists.py`), not
from the `author` field, which real databases get wrong both ways: `l10n_de` is
"by openbig.org", while custom modules often claim "Odoo S.A." or still say "My
Company". Enterprise modules are recognised by their OEEL-1 licence. A profile
(`app/upgrade/profiles.py`) names the company's tokens, its implementation
partners (whose open-licence bespoke modules are migrated as the company's own)
and the companies whose totals are compared.

**Not install-verified here.** Company modules depend on Enterprise and paid
apps that are not in the public Docker image, so `prepare` skips the sandbox by
default and labels the code *unverified*. The Odoo.sh staging build, which has
every dependency, is the real install check; `--sandbox` turns the local one on
anyway.

---

## Setup

Requires **Python 3.11+**. Docker is optional (see
[Running without Docker](#running-without-docker)).

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux
pip install -r requirements.txt
```

### Choosing a model

The AI-assisted TRANSFORM step supports **Nemotron** (NVIDIA's open models) and
**Claude**. Configure either in `.env` (`cp .env.example .env`); `python-dotenv`
loads it at import.

**Nemotron is reached over the OpenAI chat-completions protocol**, which is what
NVIDIA NIM, vLLM, SGLang, Ollama and llama.cpp all speak. That is why there is
one provider class rather than four — only the URL and model name change:

```bash
# NVIDIA NIM (hosted)
NVIDIA_API_KEY=nvapi-...
ODOOSHIFT_NEMOTRON_MODEL=nvidia/llama-3.3-nemotron-super-49b-v1

# self-hosted vLLM or SGLang — no key needed
ODOOSHIFT_NEMOTRON_BASE_URL=http://localhost:8000/v1
ODOOSHIFT_NEMOTRON_MODEL=nvidia/Llama-3_3-Nemotron-Super-49B-v1

# Ollama
ODOOSHIFT_NEMOTRON_BASE_URL=http://localhost:11434/v1
ODOOSHIFT_NEMOTRON_MODEL=nemotron-mini
```

The Ollama route is the quickest way to run this with **no API key and no
network** — it is how the provider was verified against a real model:

```bash
winget install -e --id Ollama.Ollama --scope user
```

```bash
ollama pull nemotron-mini
```

That is NVIDIA's Nemotron-Mini-4B-Instruct, 2.7 GB, and it needs no credential
(the provider sends a placeholder key, which local servers ignore). A 4B model is
markedly weaker than the hosted 49B builds — see [What a real model actually
did](#what-a-real-model-actually-did) for what that costs in practice.

Or Claude instead: `ANTHROPIC_API_KEY=sk-ant-...`
(model via `ODOOSHIFT_AI_MODEL`, default `claude-sonnet-4-6`).

`ODOOSHIFT_AI_PROVIDER` is `auto` by default: Nemotron when configured, else
Claude, else none. Set it to `nemotron`, `anthropic` or `none` to pin the choice
— naming a provider that cannot be built then **fails loudly** instead of
quietly falling back, so a typo in a key is not mistaken for a rules-only run.

Two Nemotron-specific accommodations, both automatic:

- Reasoning builds gate their chain-of-thought on a `detailed thinking off`
  system line, which is sent for you. The reply must be one JSON object, and a
  reasoning trace is one more thing to strip.
- `<think>…</think>` blocks are removed before the JSON is extracted. A trace
  often *discusses* JSON, so scanning for the answer without stripping it first
  finds the wrong object.

**Without any provider OdooShift still runs.** Every deterministic rule applies
and each AI-routed finding becomes `needs_review` rather than being silently
skipped, so the report stays honest about what was and was not migrated.

### Checking your setup

```bash
python scripts/doctor.py
```

Reports the daemon, the images, the resolved provider and the rule coverage, and
prints the exact next step for anything missing. It pulls nothing and starts
nothing.

### Production settings

| Setting | Why it matters |
|---|---|
| `ODOOSHIFT_SECRET_KEY` | Signs session cookies. Generated and written to `data/.secret_key` on first run for convenience; **set it explicitly in production** so restarts don't sign everyone out and multiple workers agree. |
| `ODOOSHIFT_COOKIE_SECURE=true` | Set when serving over HTTPS so the session cookie is never sent in the clear. |
| `ODOOSHIFT_SESSION_MAX_AGE_SECONDS` | Session lifetime (default 14 days). |

---

## Running

```bash
uvicorn app.main:app --reload
```

| URL | What |
|---|---|
| <http://127.0.0.1:8000/> | Landing page (public) |
| <http://127.0.0.1:8000/app> | Migration workspace (requires an account) |
| <http://127.0.0.1:8000/docs> | OpenAPI docs |

Create an account from the landing page, or from the shell:

```bash
curl -X POST http://127.0.0.1:8000/api/auth/signup -H "Content-Type: application/json" -d "{\"email\":\"you@example.com\",\"password\":\"a-long-enough-password\"}"
```

### Running the demo with the fixture module

`tests/fixtures/demo_module/sale_discount_approval/` is a deliberately dated v18
module. It is both the pytest fixture and the exhibition demo artifact, and
contains one instance of every mechanical breakage the 18→19 knowledge base
handles:

| Breakage | Where |
|---|---|
| `version` string `18.0.1.0.0` | `__manifest__.py` |
| removed manifest keys (`qweb`, `active`) | `__manifest__.py` |
| `attrs={...}` on fields, groups and buttons | both view files |
| `states="draft,sent"` on buttons | both view files |
| `column_invisible` inside an embedded list | `views/sale_order_views.xml` |
| `<tree>` root tag | both view files |
| `t-esc` in QWeb | `report/discount_report.xml`, `static/src/xml/` |
| `@api.multi`, `@api.one`, `@api.model_cr` | both model files |
| `name_get()` overrides | both model files |
| `states=` kwarg on a field | `models/sale_order.py` |
| `_sql_constraints` | both model files |
| legacy `odoo.define()` widget | `static/src/js/discount_widget.js` |

Zip it and upload through the UI, or via the API:

```bash
cd tests/fixtures/demo_module && zip -r ../../../demo.zip sale_discount_approval && cd -
```

On Windows PowerShell:

```powershell
Compress-Archive -Path "tests\fixtures\demo_module\sale_discount_approval" -DestinationPath "demo.zip" -Force
```

### Reviewing the UI before the pipeline lands

`scripts/seed_demo_job.py` fills a job with a migrated tree, findings, changes,
a failed-then-passing install pair, a report and a zip — written through the
normal repository and store interfaces, so the UI renders real rows in the real
schema.

```bash
python scripts/seed_demo_job.py            # seeds your most recent job
python scripts/seed_demo_job.py <job_id>
```

**It is not the pipeline.** Its transforms are crude string edits that exist only
to give the frontend believable content; they even rewrite a comment that the
real lxml-based transformer would leave alone. The shipped analyzer and
transformer work on `ast` and `lxml` trees.

### Running without Docker

If no Docker daemon is reachable, or `ODOOSHIFT_DOCKER_ENABLED=false`, the
pipeline still runs to `REPORTING` with `validation_status = SKIPPED`. The demo
never hard-fails on a missing daemon — but a `SKIPPED` job is always reported as
**unverified**, never as passing.

---

## Tests

```bash
pytest                      # everything except the Docker end-to-end test
pytest -m "not docker"      # explicit
pytest -m docker            # requires a running Docker daemon
```

Tests run against an isolated temp data directory and a fresh SQLite file, so
they never touch your real `./data`.

**492 passing, 2 skipped.** The 2 skips are the `docker` marker.

---

## Verification status

What has actually been observed running, versus what has only been tested against
a substitute. Worth stating plainly, because this tool's central claim is that
*the sandbox is the only truth* — and that claim deserves the same scepticism it
applies to everything else.

| Component | Status |
|---|---|
| Analyzer, rules, domain translator, transformer | **Verified.** Pure logic, real coverage. |
| Orchestrator, reporter, self-correction loop | **Verified** end to end through the live API — every branch driven with a stubbed sandbox. |
| Nemotron provider | **Verified** against a real HTTP server speaking the OpenAI chat-completions protocol ([test_nemotron_provider.py](tests/test_nemotron_provider.py), 18 tests). Drives the genuine `openai` SDK over a socket: request body, the reasoning-toggle line on the wire, `<think>` stripping, fence stripping, truncation, token accounting, the repair retry and the cache. |
| A real Nemotron model | **Verified, with a caveat that matters.** `nemotron-mini` (NVIDIA Nemotron-Mini-4B-Instruct) served by Ollama produced a correct `name_get` → `_compute_display_name` port on the first call. But run across the whole fixture it made the install **fail**, where rules-only passes. See [What a real model actually did](#what-a-real-model-actually-did). |
| Hosted Nemotron (49B / NIM) | **Unverified.** No API key was available. This is the configuration likely to actually help. |
| Docker sandbox | **Verified.** The migrated demo module installs into a real `odoo:19` container with **exit code 0**, in ~37s. `pytest -m docker` passes. |

The remaining gap is the hosted model, and it is the one worth closing next: a
4B local model demonstrably makes the result worse, so the AI step's value is
still unproven at any useful quality. Rules-only is the configuration that
currently passes.

### The sandbox is verified

The migrated demo module installs into a real `odoo:19` container with exit code
0. Run it yourself — launch Docker Desktop (it does not autostart), then:

```bash
pytest -m docker -v
```

Roughly 80s warm, a few minutes cold while `odoo:19` and `postgres:15` pull.

**What the first real run caught.** Two defects that 492 unit tests could not
have found, because neither is visible without Odoo's own view validator:

1. **A missing rule.** Odoo 19 tightened `<group>` inside `<search>` — it rejects
   both `expand` and `string` and expects `<field>` children. The familiar
   `<group expand="0" string="Group By">` wrapper is invalid three ways over, and
   RelaxNG refuses the *whole view*, aborting the install. The fix
   (`xml.search_group_by_unwrap`) unwraps the wrapper and hoists its filters
   directly into the search view; a `<group>` holding real fields is declined
   instead, since unwrapping layout would silently change the UI.
2. **A bug in this project's own validator.** It passed `--without-demo=all`,
   which Odoo 19 answers with *"invalid boolean value: 'all', assume True"*.
   Harmless in effect, but a deprecation warning in our own install log
   undermines the log we ask people to trust. Now version-aware.

That is the whole argument for "the sandbox is the only truth", demonstrated
rather than asserted.

**Known non-fatal warnings** the install still reports, each already surfaced as
a needs-review finding rather than silently fixed: `_sql_constraints` is
unsupported in 19 (use `models.Constraint`), and the `states=` and `tracking=`
field kwargs are unknown parameters.

If Docker Desktop crashes on startup with an AF_UNIX socket error
(`initializing Inference manager` / `Secrets Engine` … *the file cannot be
accessed by the system*), set `EnableDockerAI` to false in
`%APPDATA%\Docker\settings-store.json` and move `%LOCALAPPDATA%\Docker\run`
aside. The orphaned socket files cannot be deleted — not even with
`fsutil reparsepoint delete` — but renaming the parent directory works.

**A note on the 120s install timeout.** That is the spec's number and remains the
production default, but the demo fixture depends on `sale_management`, which
pulls in `sale`, `account`, `product`, `mail`, `portal`, `payment` and `web` — a
cold install of minutes, not seconds. At 120s the run would be killed mid-install
and reported as a *failure*, which says nothing about whether the migration was
correct. The `docker`-marked tests therefore raise the budget to 900s, and the
timeout assertion says explicitly that a kill means the budget was too small.
Raise `ODOOSHIFT_INSTALL_TIMEOUT_SECONDS` for real modules of this size.

### What a real model actually did

The provider was verified against a genuine Nemotron: `nemotron-mini`
(NVIDIA Nemotron-Mini-4B-Instruct) served locally by Ollama, no API key.

**One call, done well.** Asked to port `name_get`, it produced:

```python
@api.depends('discount_percent')
def _compute_display_name(self):
    for record in self:
        record.display_name = "%s (%.2f%%)" % (record.name, record.discount_percent)
```

Valid Python, `name_get` gone, and — the subtle part — it correctly did *not*
declare a `display_name` field, because `models.Model` already defines one. That
is the right Odoo 17+ pattern. Though note `@api.depends` omits `'name'`, which
the string interpolates: the computed value would not refresh when `name`
changes. Correct enough to install, wrong enough to matter.

**The whole fixture, less well.** Run across every AI-routed finding — 15 calls,
16,671 tokens in / 5,057 out, six files edited — **the install failed**, where the
rules-only pipeline passes with exit 0. The report said so in its own first line:

> **Not verified — the install failed.** The diffs below are what the pipeline
> produced, but Odoo did not accept the result. Do not ship this without fixing
> the errors in the install log.

That is the design working, not failing. A 4B model rewriting whole files
produced worse code than deterministic rules, the sandbox caught it, and nothing
was presented as verified. The `partial` flag, the banner and the needs-review
list all told the truth about a run that made things worse.

Two things the audit trail exposed, both worth knowing before trusting a small
model here:

- **Rationales degrade into parroting.** Several read as the rule's own
  `ai_context` echoed back rather than a one-line justification, e.g. *"Migrate
  SaleDiscountApproval from Odoo 18.0 to Odoo 19.0. Odoo 19 introduced
  declarative model constraints alongside…"*. The 300-character bound keeps the
  report readable, but a weak model pollutes provenance.
- **Retries re-ask, so edits compound.** Because each round re-detects, a finding
  the model failed to fix is asked again, and the same file accumulates several
  AI edits (`xml.tree_in_xpath` fired three times on one view). Defensible — the
  finding genuinely still existed — but it burns tokens re-litigating a fix that
  is not landing, and the hash chain grows without converging.

**Recommendation.** Use rules-only, or a hosted Nemotron (`llama-3.3-nemotron-super-49b-v1`
on NIM), for anything real. `nemotron-mini` is useful for exercising the plumbing
and not much more. This is exactly why the AI step is one narrow, bounded,
fully-audited stage behind a sandbox that has the final say.

### Defects found by reviewing the sandbox

Found by reading the code and the official image's entrypoint, not by running it:

1. **Every install would have failed.** The image's `/entrypoint.sh` ends with
   `exec odoo "$@" "${DB_ARGS[@]}"`, building `DB_ARGS` from `HOST`/`PORT`/
   `USER`/`PASSWORD` and defaulting `HOST` to `db`. Odoo lets the *last*
   occurrence win, so our `--db_host odooshift-db-…` was silently overridden by a
   hostname that does not exist on the internal network. Connection details now
   go in the environment, which is what the entrypoint actually reads.
2. **The 120s timeout could not fire on a hang.** The deadline was checked inside
   the log loop, which blocks waiting for a line a wedged container never sends —
   so the bound only applied to installs that were still talking, the one case
   that does not need killing. Logs are now drained on a separate thread while
   the main thread waits on the container with the real budget.
3. **A first-run image pull could time out.** `docker.from_env()` defaults to a
   60s per-request timeout — shorter than the install budget it has to outlive,
   and far shorter than fetching ~1GB of Odoo. The pull is now streamed with
   per-layer progress instead of blocking silently.
4. **Postgres on a tmpfs charged the database to `mem_limit`,** risking an
   OOM-kill mid-install that would surface as an unexplained failure rather than
   a migration problem.
5. **Uploaded file modes were platform-dependent.** Windows has no POSIX modes,
   so `tarfile` synthesised them from the read-only flag — a route to an addon
   arriving unreadable. Members are now normalised.

Each has a regression test. (1) and (2) are the ones that would have cost real
debugging time.

---

## API surface

Everything under `/api/jobs` requires a session and is scoped to the calling
account.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/auth/signup` | Create an account, start a session |
| `POST` | `/api/auth/login` | Verify credentials, start a session |
| `POST` | `/api/auth/logout` | Clear the session cookie |
| `GET` | `/api/auth/me` | The signed-in account |
| `GET` | `/api/health` | Liveness probe |
| `GET` | `/api/versions` | Known versions (+ whether each is verifiable) and adjacent hops (+ whether each is implemented) |
| `GET` | `/api/plan` | The hop chain a given source→target would take |
| `POST` | `/api/jobs` | Multipart zip + `source_version` + `target_version` → `{job_id, plan, warnings}` |
| `GET` | `/api/jobs` | This account's jobs, newest first |
| `GET` | `/api/jobs/{id}` | Full state: findings, changes, attempts, token usage, artifact availability |
| `DELETE` | `/api/jobs/{id}` | Delete a job and all its artifacts |
| `GET` | `/api/jobs/{id}/files` | Per-file disposition (auto-fixed / needs-review / unchanged) |
| `GET` | `/api/jobs/{id}/diff/{path}` | Old vs new content for one file, plus its audit rows |
| `GET` | `/api/jobs/{id}/events` | SSE stage transitions + install log (honours `Last-Event-ID`) |
| `GET` | `/api/jobs/{id}/report` | Markdown report |
| `GET` | `/api/jobs/{id}/download` | Migrated module zip |

`POST /api/jobs` rejects, with `422`: a non-zip payload, an archive with no
`__manifest__.py`, an unknown Odoo version, and a target that is not strictly
newer than the source. Oversized uploads get `413`.

---

## Accounts and isolation

- Passwords are hashed with **argon2id**. The plaintext is never stored, logged
  or returned.
- The session is a **signed, HttpOnly, SameSite=Lax cookie** carrying only the
  user id — nothing an attacker could tamper into a privilege. It has a max age,
  so a stolen cookie expires. There is no server-side session table.
- Failed logins are indistinguishable between "no such user" and "wrong
  password", and the unknown-user path still verifies against a dummy hash so
  the two take comparable time. Repeated failures are throttled per IP+email.
- **Ownership is enforced in the repository, not just in route handlers.**
  `get_job` / `list_jobs` take a mandatory `owner_id` keyword, so a new route
  cannot forget to scope its read; pipeline-internal reads must say
  `owner_id=ANY_OWNER` on purpose.
- Another account's job returns **404, not 403**, so the API never confirms which
  job ids exist.

---

## Architecture

```
app/
├── main.py         FastAPI app, routes, auth deps, SSE, page serving
├── auth.py         argon2 hashing, signed session cookies, email/password rules
├── config.py       env settings, version ladder, hop planning, bounds
├── db.py           engine, session scope, additive schema migration
├── models.py       SQLAlchemy: User, Job, Finding, Change, Attempt
├── storage.py      ArtifactStore / JobRepository / UserRepository interfaces
├── packaging.py    safe zip inspect / extract / repack
├── schemas.py      Pydantic wire format
├── pipeline/
│   ├── events.py         SSE event bus with per-job replay
│   ├── orchestrator.py   state machine
│   ├── analyzer.py       AST + lxml walkers → findings
│   ├── transformer.py    rule transforms, then AI transforms
│   ├── validator.py      Docker sandbox install
│   ├── corrector.py      traceback parse + bounded retry loop
│   └── reporter.py       diffs, report.md, zip
├── kb/
│   ├── rules.py           rule registry (dataclasses) + loader
│   └── rules_18_to_19.py  the v18→v19 rules
├── ai/
│   ├── client.py     provider wrapper, retries, cache
│   └── prompts.py    transform + self-correct templates
└── static/
    ├── landing.html / landing.css   public marketing page + auth modal
    ├── app.html / app.js            migration workspace
    └── theme.css                    Odoo design tokens (light + dark)
```

### Frontend

Odoo's own design language: plum primary `#714B67`, teal accent `#017E84`, the
warm off-white backend chrome. **Light by default**, because the Odoo backend is
light — a dark variant follows Odoo 17's dark mode and the choice persists. The
install-log pane is always dark; it's a terminal.

No build step. Libraries via CDN: **Tailwind** (layout utilities only — all
colour lives in `theme.css`), **Alpine.js** (reactivity), **jsdiff** (real LCS
line diffing), **highlight.js** (syntax colour), **marked** (report markdown).
Icons are an inline SVG sprite rather than an icon library, so they survive
Alpine re-renders with no flicker and no extra request.

Diffs are computed **client-side**: the server hands over old and new file text
and stays a dumb, cacheable content source, so rendering can change without
touching the backend.

### Storage is behind an interface

`app/storage.py` defines three abstractions the pipeline depends on:

- **`ArtifactStore`** — byte blobs and source trees for a job
- **`JobRepository`** — job / finding / change / attempt records
- **`UserRepository`** — accounts

v1 ships `LocalArtifactStore` (filesystem under `./data/jobs/<job_id>/`) plus
`SqlJobRepository` / `SqlUserRepository` (SQLite via SQLAlchemy). Swapping in
Supabase means adding new implementations and changing the provider functions in
`app/main.py` — no pipeline code changes.

A job workspace looks like:

```
data/jobs/<job_id>/
├── upload.zip            the exact bytes the user uploaded
├── original/<module>/    pristine source; never mutated (diff baseline)
├── migrated/<module>/    the working tree the pipeline edits
├── report.md
└── migrated.zip
```

### Schema changes

`init_db()` runs `create_all` **and** an additive migration pass: any nullable
column present in the models but missing from the live table is added with
`ALTER TABLE ... ADD COLUMN`. `create_all` alone only creates missing *tables*,
so adding a column would otherwise leave every existing database raising
`no such column` at runtime. Anything non-additive (dropping a column, changing
a type, a NOT NULL column with no default) raises rather than guessing — add a
real migration, or adopt Alembic, at that point.

### Auditability

Every mutation of user code writes one `Change` row carrying the file path,
sha256 of the file before and after, a one-line rationale, the source
(`rule` | `ai`), the KB rule id, and which self-correction round produced it. A
reviewer can verify the report against the shipped zip without trusting the tool.

---

## Safety and bounds

Uploaded code is untrusted and is **never imported or executed** in the app
process — manifests are read with `ast.literal_eval`, Python with `ast`, XML with
`lxml`. The only place uploaded code runs is the disposable container.

| Bound | Default | Env var |
|---|---|---|
| Upload size | 20 MB | `ODOOSHIFT_MAX_UPLOAD_BYTES` |
| Uncompressed size (zip-bomb guard) | 200 MB | `ODOOSHIFT_MAX_UNCOMPRESSED_BYTES` |
| Zip entries | 5000 | `ODOOSHIFT_MAX_ZIP_ENTRIES` |
| Self-correction attempts | 3 | `ODOOSHIFT_MAX_CORRECTION_ATTEMPTS` |
| Install timeout | 120 s | `ODOOSHIFT_INSTALL_TIMEOUT_SECONDS` |
| Container memory | 2g | `ODOOSHIFT_CONTAINER_MEMORY` |
| AI output tokens | 8000 | `ODOOSHIFT_AI_MAX_OUTPUT_TOKENS` |
| Login failures per IP+email / 5 min | 8 | *(constant in `app/main.py`)* |

Archive entries are rejected if they are absolute, contain `..`, or are symlinks;
every write is re-validated against the job workspace root after path resolution.

---

## The knowledge base

```
app/kb/
├── rules.py            Rule dataclass, scopes, registry, coverage derivation
├── detectors.py        shared ast/lxml predicates so rules read as sentences
├── rules_14_to_15.py   pre-14 removals (sweeps) + Odoo 15 (t-out, assets, create_multi)
├── rules_15_to_16.py   Odoo 16 (ES modules / OWL 2, assets_qweb, selection_add)
├── rules_16_to_17.py   Odoo 17 (attrs, states, name_get, settings views) — the big one
├── rules_17_to_18.py   Odoo 18 (tree → list, and every string naming the view type)
└── rules_18_to_19.py   Odoo 19 + target-wide manifest and security-CSV checks
```

A rule owns its own detection. The analyzer parses each file once and hands the
tree to every applicable rule of the matching detector kind (`ast`, `xml`,
`manifest`, `csv`, `js`), so the analyzer stays rule-agnostic and Odoo knowledge
stays in `app/kb`.

### Adding a rule

```python
from app.kb.rules import Rule, RuleScope, register

register(
    Rule(
        id="xml.some_tag_rename",
        category="view_arch",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,      # or HOP with source_version/target_version
        applies_from="21.0",        # the release where the replacement exists
        confidence=Confidence.HIGH,
        pattern_description="<oldtag> was renamed to <newtag>.",
        detect=_detect_old_tag,     # yields RawFinding objects
        mechanical_fix=_rename_tag, # or None to route to the AI
        ai_context="In Odoo 21, <oldtag> ...",
    )
)
```

- `confidence=REVIEW` or `always_review=True` marks findings `needs_review` even
  after a successful edit — required for anything the install sandbox cannot
  prove. Every JavaScript rule is `always_review`, and a test enforces it.
- `mechanical_fix=None` routes the finding to the AI with `ai_context` injected.
  A test enforces that every non-mechanical rule has `ai_context`.
- Registering the rule is what makes the hop "implemented"; there is no separate
  list to update.

To support a version beyond 20, add it to `KNOWN_VERSIONS` (ordered, oldest
first) and its image to `DOCKER_IMAGE_BY_VERSION` once one is published.
`VERSION_HOPS` and the planner derive from the ladder automatically.

### The domain translator

Odoo domains are **prefix (Polish) notation**, so grouping is positional rather
than delimited:

```python
['|', ('a', '=', 1), '&', ('b', '=', 2), ('c', '=', 3)]
# -> a == 1 or b == 2 and c == 3
```

A regex cannot work that out, so [domain.py](app/kb/domain.py) is a real parser
producing a node tree, then renders Python with correct parenthesisation. The case
a naive translator gets wrong:

```python
['&', '|', ('a', '=', 1), ('b', '=', 2), ('c', '=', 3)]
# -> (a == 1 or b == 2) and c == 3      <- parens are load-bearing
```

Two decisions worth knowing:

- **`= False` becomes `not field`, not `field == False`.** An unset x2many is
  `[]`, and `[] == False` is `False` in Python, so the literal comparison is
  actively wrong. This is Odoo's own documented conversion.
- **Search-only operators raise.** `like`, `ilike`, `child_of`, `any` have no
  meaning in a view modifier. Emitting something plausible would be worse than
  declining, so the fix leaves the code alone and the finding becomes
  needs-review.

### Formatting-preserving edits

Re-serialising an `lxml` tree reformats the whole file, which would make every
migration diff unreviewable. So the transformer **finds** with a real parser and
**applies** as surgical string edits, leaving indentation, attribute order and
comments byte-identical. [xmltext.py](app/kb/xmltext.py) is a quote-aware start-tag
scanner, needed because Odoo attribute values legitimately contain `>`:

```xml
attrs="{'invisible': [('amount', '>', 100)]}"
```

Comments are skipped, so the fixture's own explanatory header mentioning
`attrs=` and `<tree>` survives untouched — there are tests for exactly that.

Translated expressions are XML-escaped on the way back in; `amount <= 100`
written literally into an attribute is not well-formed XML.

### Declining is a first-class outcome

A `FixResult` carries `applied` *and* `declined`. A fix that cannot make a
faithful edit leaves the source untouched and records why, which becomes a
needs-review note rather than a silent half-migration. `always_review` beats a
successful edit: `t-raw` → `t-out` changes escaping behaviour, so it is rewritten
*and* flagged.

### The sandbox

[validator.py](app/pipeline/validator.py) is the only stage that proves anything.

- **A private network with `internal=True`**, so Odoo can reach its Postgres and
  nothing else — no internet, no host network.
- **The module is uploaded with `put_archive`, not bind-mounted.** No host path is
  exposed to the container, and it sidesteps host path translation entirely
  (which matters on Windows, doubly so under OneDrive).
- Both containers are memory-capped, `no-new-privileges`, pid-limited, and removed
  in a `finally` block — on success, failure, timeout, or an exception mid-run.
  Three tests cover those teardown paths.
- Postgres runs with `fsync=off` on a tmpfs: the sandbox is thrown away, so
  durability buys nothing and costs install time.

```
odoo --init <module> --database scratch_<job> --stop-after-init --no-http --without-demo=all
```

**Exit code 0 is the only pass.** Anything else is `FAILED`. An *infrastructure*
problem — no daemon, image pull failure, Postgres never ready — is `SKIPPED`, never
`FAILED`: a broken sandbox is not a broken module, and blaming the user's code for
it would be a lie. `ValidationOutcome.verified` is false for `SKIPPED`, so no code
path can mistake it for a pass.

A container that already exited is **never** reported as timed out, even if the
budget elapsed while its last lines were read — there is a real exit code, so it
gets reported. Only a still-running container at the deadline is killed.

### The self-correction loop

[corrector.py](app/pipeline/corrector.py) parses the install log into a `Blame`,
using ordered patterns, most specific first:

| Kind | Signal |
|---|---|
| `EXPLICIT` | `ParseError: while parsing views/x.xml:24` |
| `TRACEBACK` | deepest traceback frame *inside the module* |
| `INFERRED` | a removed member in the message (`no attribute 'one'`) matched against file contents |
| `MENTIONED` | the log names a module file but pinpoints nothing |

Framework frames under `dist-packages/odoo/` are never blamed, and when the caller
supplies the module's file list, a path outside it is not a candidate — blaming a
file the module doesn't contain would send the next attempt to re-transform
nothing.

The cap is three attempts, but the loop **also stops when it isn't converging**:

- the previous round changed nothing → retrying reproduces the same failure
- the same failure signature recurs → the loop is going in circles

The signature is deliberately coarse (file + error type + message, no line
numbers) because line numbers shift as fixes land while the underlying problem
stays put. Whatever survives the loop is marked `needs_review` — never silently
shipped.

### The AI transform

One request per **file**, not per finding — two rules touching the same file
would otherwise race and the second would overwrite the first. The model gets the
whole file, the rule's own description of what the target version changed (the
knowledge base is the authority, not the model's memory), and the offending span.

The reply contract is one JSON object, `{"new_code", "rationale"}`, and
[parsing.py](app/ai/parsing.py) treats it as hostile input. Recoverable damage is
recovered — markdown fences, a sentence of preamble, trailing "let me know if…",
`<think>` traces. Brace matching is **string-aware**, because the payload
routinely contains the delimiters used to find it:

```python
{"new_code": "attrs = {\"invisible\": [(\"state\", \"!=\", \"draft\")]}\n", ...}
```

A naive `text[find("{"):rfind("}")+1]` mangles exactly the code this tool exists
to produce.

What is **not** recovered:

- **A truncated reply is rejected without parsing.** Hitting the output ceiling
  can still yield valid JSON holding half a file, and half a file written into
  someone's module is worse than no answer.
- **An oversized file is declined, not truncated** (`ai_max_input_chars`).
- **A malformed reply is retried exactly once**, showing the model its own
  output — markedly more effective than restating the contract. Then it stops.

Three outcomes, and only one of them edits anything:

| Outcome | Result |
|---|---|
| valid new code | file written, `Change` row with `source=AI` |
| **returned unchanged** | nothing written, nothing recorded — an honest refusal, which the prompt explicitly invites |
| unparsable / unreachable / oversized | nothing written, finding stays `needs_review` |

That middle row matters more than it looks: a no-op recorded as a change would
put a hash pair in the report that the downloaded zip cannot corroborate.

**`always_review` beats a successful edit.** The model may rewrite the legacy
JavaScript, and that edit is audited — but the finding stays `needs_review`,
because no module install exercises browser code. A green install is not
evidence about JS.

The cache is keyed on `sha256(code) + source_ver + target_ver + rule + provider +
model`. The spec asks for the first three; the last three are there because they
change the answer — serving a Claude transform after switching to Nemotron would
misattribute an audited change. **Corrections are never cached**, since the
cached answer for that span is precisely the one that just failed to install.

### The orchestrator

[orchestrator.py](app/pipeline/orchestrator.py) owns every job state transition
and is the only thing that decides a job is done. Two invariants it enforces:

- **A non-partial `DONE` requires exit code 0.** Failed, unverified, or
  outstanding review work all mean `partial`.
- **REPORTING always runs** — a failed or unverified job still gets diffs, a
  report and a zip, because those are what let someone see what happened. Even
  `FAILED` writes a post-mortem.

It is fully synchronous; the API drives it with `asyncio.to_thread` so the
blocking Docker work stays off the event loop while the thread-safe event bus
streams the install log live. `POST /api/jobs` returns before the run starts, and
the bus replays retained events, so a client connecting afterwards still sees the
whole run from the beginning.

Set `ODOOSHIFT_AUTORUN_PIPELINE=false` to accept uploads without starting the
pipeline (workers down, or inspecting a `QUEUED` job).

Deleting a job is **refused with 409 while it is mid-run** — removing the
workspace under a running migration races its file writes, which fails outright
on Windows and leaves a half-deleted tree elsewhere. `QUEUED` and terminal jobs
delete freely.

### The report

Written to be checkable, not reassuring:

- The **verification verdict is the first thing on the page** — "Verified", "Not
  verified — the install failed", or "Unverified … This is not a pass".
- **Needs review comes before the diffs**, because it is the part that needs a
  human.
- Every change records its rationale and `old_hash → new_hash`. Successive edits
  to one file **chain** (each `new_hash` is the next `old_hash`), so the sequence
  is verifiable against the downloaded zip.
- Diffs are built from the `Change` rows, not by comparing trees — so a file that
  differs with no audit row would show up as a bug rather than being papered over.

### Analyzer safety

Uploaded code is hostile until proven otherwise:

- Manifests go through `ast.literal_eval`, never `exec`. A manifest containing
  code becomes a finding — there is a test that plants a file-writing payload and
  asserts it never runs.
- XML is parsed with `resolve_entities=False, no_network=True`, so an XXE payload
  cannot read local files or make an outbound request. Also tested.
- A file that fails to parse becomes a `needs_review` finding rather than an
  exception, so one broken file cannot abort a run.
- A rule that raises is reported as an `analyzer_error` finding against the file
  it was inspecting; a buggy rule degrades coverage instead of sinking the job.
