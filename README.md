<p align="center">
  <img src="backend/app/static/img/mark.svg" width="96" alt="Playforge logo">
</p>

<h1 align="center">Playforge</h1>

<p align="center">
  <strong>Self-hosted web console for Ansible, with an AI assistant that checks its own output.</strong><br>
  One container. No Postgres, Redis or Receptor.
</p>

<p align="center">
  <a href="https://github.com/mar0ls/playforge/actions/workflows/ci.yml"><img src="https://github.com/mar0ls/playforge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://codecov.io/gh/mar0ls/playforge"><img src="https://codecov.io/gh/mar0ls/playforge/graph/badge.svg" alt="Coverage"></a>
  <a href="https://hub.docker.com/r/mar0ls/playforge"><img src="https://img.shields.io/docker/pulls/mar0ls/playforge" alt="Docker pulls"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-blue" alt="GPL-3.0"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#features">Features</a> ·
  <a href="#ai-providers">AI providers</a> ·
  <a href="#access-control">Access control</a> ·
  <a href="SECURITY.md">Security</a> ·
  <a href="docs/threat-model/STRIDE.md">Threat model</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

![Playforge dashboard](assets/screen.png)

## See it work

A real session, recorded against a local model served by Ollama (`deepseek-r1:14b`
here; waiting time is fast-forwarded): the assistant writes a playbook, then the
agent fixes a failed run and the fixed playbook is run again.

Playforge is not tied to that model. It works with any model Anthropic, OpenAI,
Ollama or an OpenAI-compatible server such as vLLM can serve (see
[AI providers](#ai-providers)); how well the agent does depends on the model.

![Generating a playbook and fixing a failed run with the agent](assets/demo.gif)

This model also reports a dry run it never performed. Playforge states that the
change was not verified, next to the model's own summary.

## Why Playforge

| Runs anywhere | Keeps you in control | AI you can check |
|---|---|---|
| One `docker compose up`, state in one directory, works air-gapped. | Every project is a git repository. Every save is a commit you can diff or restore. | Module names are verified against `ansible-doc`, and a rule engine flags lockouts and destructive tasks. |

## Screenshots

| Editor with inline lint and file history | Failed run with per-host results |
|---|---|
| ![Playbook editor](assets/editor.png) | ![Run details](assets/run.png) |

## Features

**Projects & runs**
- Import an existing Ansible project from a local path, a `.zip`, or `git clone`
  (Gitea/GitHub) — junk like `.venv/` and caches is filtered out automatically.
- Every project is its own git repo with an auto-commit on each save: free undo,
  diff and history. Push/pull to a remote when you want.
- Run playbooks (full or by tags) with live per-task output, a structured
  pass/fail summary, and a global, filterable run history.
- Auto-detects playbooks/inventories/roles; works with both the scaffolded layout
  and flat repos (playbook + `hosts.ini` at the root).
- Cron scheduler in-process (APScheduler — no extra worker), run templates,
  environments, ad-hoc commands.

**Accounts & limits**
- Accounts with admin, operator and viewer roles; sign-out and password changes
  revoke sessions.
- A run timeout and a cap on parallel runs, with a queue for the rest.
- An audit log of account changes, secret reads and agent actions.

**Secrets**
- Credentials (SSH keys, SSH passwords, vault/become passwords, WireGuard)
  encrypted at rest with Fernet.
- Ansible Vault for in-repo secrets — encrypt/decrypt/view from the UI.

**Editor & dependencies**
- Monaco editor with inline ansible-lint, sandboxed because it loads the
  project's own plugins (needs Linux 5.13 or newer on the Docker host), per-file
  commit history (View / Restore past versions), structured inventory editing (INI + YAML).
- Playbook builder (simple → advanced: handlers, loops, `serial`, `become` per task).
- Ansible Galaxy: install/remove roles & collections by name or from `requirements.yml`.

**Operations**
- **Credential test** — probe an SSH key, SSH password, or sudo password against
  an inventory before running a 30-task playbook; per-host ✓/✗ result.
- **Ad-hoc command builder** — any module + args + host pattern in one form
  (not just "ping all").
- **`--limit` quick-pick** — click groups/hosts from the inventory to build the
  Ansible `:`-separated limit string.
- **Run artifacts** — files a run wrote into the repo are committed automatically;
  the run-detail page previews them inline or opens them in the editor.
- **Per-schedule timezone** — cron expressions interpret in any IANA timezone
  (`Europe/Warsaw`, `America/New_York`, …); next-fire times honour DST.

**AI assistant**
- **Chat** on every page (slide-out dock) and a full page — *one shared conversation*,
  live-synced and remembered across refreshes. Replies stream in token-by-token.
- **Agent mode**: a tool-using agent that actually works on a project — it inspects
  files, writes/edits/moves them, installs collections, and can **dry-run (`--check`)
  or run** a playbook, then read the failures and fix them. It uses the
  self-checking layers below (a hallucinated module is sent back for correction, and
  flagged to you if it survives), every change
  is a separate git commit you can revert, and each capability is opt-in
  (read-only → "allow changes" → "allow delete / web").
- **NL → playbook**: describe what you want, get a reviewable spec + YAML.
- **Remediation loop**: after a failure, get a concrete fix and re-run only the
  failed hosts — or one-click **Fix with agent** to have the agent read the run,
  patch the playbook, and preview it.
- **Pre-run preview**: a `--check` dry-run narrated in plain language ("what will
  change, where").
- **Auto-runbook**: living Markdown docs generated from your playbooks.
- **Self-checking layers** behind all of it:
  - *Anti-hallucination* — module names validated against `ansible-doc`
    (`ansible.builtin.ufw` → flagged as fake; `community.general.ufw` → "install
    the collection", not "doesn't exist").
  - *Rule engine* (neuro-symbolic) — catches lockout, destructive ops,
    contradictions, handler misuse, malformed structure, even inside roles.
  - *RAG / BM25* — grounds answers in the modules actually installed and in your
    project's real file contents. Works offline; optional web-fetch from
    docs.ansible.com when you allow it.

## Quick start

```bash
git clone https://github.com/mar0ls/playforge.git
cd playforge
cp .env.example .env   # optional — for the first admin account, AI keys, etc.
docker compose up -d   # → http://127.0.0.1:8765
```

This pulls the published image; nothing is built locally. `docker-compose.yml`
also runs on its own if you'd rather not clone — download that one file and run
`docker compose up -d` next to it.

`curl -s localhost:8765/health` reports the running version and schema version.
Pin a version with `PLAYFORGE_VERSION=2.0.0` in `.env`; `latest` only ever moves
to a stable release.

The `.env` step is optional: with no `.env` you create the administrator account
at `/setup` on first start, and there is no AI until you configure a provider.

## AI providers

Choose a provider under **Settings → AI assistant**. Settings take effect
immediately; `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and `OLLAMA_URL` in `.env`
serve as defaults.

| Provider | What you need |
|---|---|
| Anthropic | API key |
| OpenAI | API key |
| OpenAI-compatible (vLLM, LiteLLM, LocalAI, …) | Base URL and model name; API key only if the server requires one |
| Ollama | Server URL and a pulled model |

### vLLM and other OpenAI-compatible servers

The model server can run on a different machine, for example a GPU host on the
same network:

```bash
# on the GPU host (192.168.1.50 in this example)
vllm serve Qwen/Qwen3-8B --host 0.0.0.0 --port 8000   # add --api-key <secret> to require one

# on the Playforge host: check that the container can reach it
docker compose exec app curl -s http://192.168.1.50:8000/v1/models
```

In **Settings** select *OpenAI (or compatible)*, set **Base URL** to
`http://192.168.1.50:8000/v1`, click **Refresh models**, pick one and save. If
the server runs on the Docker host itself, use
`http://host.docker.internal:8000/v1` instead. If the `curl` check fails, open
the port in the GPU host's firewall.

Playforge adapts to what the server accepts: models without a `system` role,
servers without JSON mode, small context windows and reasoning models that
return their thinking separately.

| Message | What to do |
|---|---|
| *Cannot reach the model server* | From inside the container `localhost` is the container. Use `host.docker.internal` or the server's address. |
| *answered 404* | The model name must match what the server serves. Use **Refresh models**. |
| *answered 401 / 403* | Enter the key the server was started with. |
| *used its whole token budget* | A reasoning model never reached the answer. Disable thinking on the server, or raise its context length. |

Agent mode and playbook generation depend on the model following instructions;
small models may answer in chat but fail at multi-step tasks.

## Access control

Signing in always takes an account. Roles are **admin**, **operator** and
**viewer**: viewer reads, operator also runs playbooks and edits files, admin
also manages credentials, users and settings. Every API route declares the
capability it needs, and an unmapped route denies everyone.

On first start, create the administrator, who then adds the other accounts on the
**Users** page:

```bash
# open /setup and paste the token from the log
docker compose logs app | grep "SETUP TOKEN"

# or, for automated deploys, set in .env or your orchestrator
ANSIBLE_GUI_ADMIN_USER=admin
ANSIBLE_GUI_ADMIN_PASSWORD=...        # or ANSIBLE_GUI_ADMIN_PASSWORD_FILE=/run/secrets/pw
```

Until that account exists nothing else is reachable. The token is there because
the port is published on `0.0.0.0`: without it, whoever got there first could
claim the instance.

Passwords need at least 12 characters with a lowercase letter, an uppercase
letter, a digit and a special character. Signing out, or changing a password,
ends every session of that account.

Behind a TLS proxy, make sure it sends `X-Forwarded-Proto` so the session cookie
is marked `Secure`, or set `ANSIBLE_GUI_COOKIE_SECURE=1`.

Runs are stopped after 60 minutes (`ANSIBLE_GUI_RUN_TIMEOUT_MINUTES`), and at
most 4 execute at once (`ANSIBLE_GUI_MAX_PARALLEL_RUNS`); the rest wait.

**Upgrading from 1.x:** the open mode and `ANSIBLE_GUI_PASSWORD` are gone. If
you had no accounts, open `/setup` after the upgrade. Existing sessions end.

Failed logins are throttled per client address — 5 attempts, then a lockout
doubling from 30s to 15 minutes.

State-changing requests are checked for cross-site origin, and a browser must
also send a CSRF token. A client that never loads a page — `curl`, a script,
`make lab-regression` — sends no `Origin` and picks up no cookie, so it needs no
token and is unaffected. [SECURITY.md](SECURITY.md) explains why that is the
coherent rule rather than a way around the check.

### Optional

- **Run isolation**: `ANSIBLE_GUI_RUN_ISOLATION=1` runs playbooks in a sandbox
  that can't see `/data`, so a playbook can't read the credential vault or other
  projects. Needs two `security_opt` lines in `docker-compose.yml` — see
  [SECURITY.md](SECURITY.md) for the trade-off. Off by default.
- **Import your projects**: bind-mount their directories read-only (see the
  commented `/import/*` examples in `docker-compose.yml`).
- **Naming note**: the image and container are `playforge`; environment variables
  keep the `ANSIBLE_GUI_*` prefix for backward compatibility.

## Upgrading & backups

State lives in `./data`: the SQLite DB, one git repo per project, and `master.key`
— the key the credential vault is encrypted with. **Lose `master.key` and the
stored credentials are gone.**

```bash
scripts/backup.sh                    # → ./backups/playforge-backup-<version>-<stamp>.tar.gz
docker compose pull && docker compose up -d
curl -s localhost:8765/health        # version + schema_version
```

Backups are safe to take while the app runs — the DB goes through SQLite's online
backup API, so it can't catch a half-written transaction. The archive is `0600`
and contains the master key and your project repos; encrypt it before it leaves
the host:

```bash
gpg --symmetric --cipher-algo AES256 backups/playforge-backup-*.tar.gz
```

Schema migrations run on start and are recorded in the DB, so upgrading across
several versions at once is fine. Downgrading isn't supported — an older build
against a newer database logs a warning rather than half-working. To go back:

```bash
docker compose down
scripts/restore.sh backups/playforge-backup-1.0.0-<stamp>.tar.gz
```

`restore.sh` won't overwrite a populated `./data` without `--force`, and moves the
existing directory aside rather than deleting it.

## Try the self-checking loop

See it end to end without a remote host:

```bash
# creates a project + a deliberately failing run on localhost
PLAYFORGE_USER=admin PLAYFORGE_PASSWORD='...' scripts/demo.sh
```

It prints a run URL — open it and click **Fix with agent**: the agent reads the
failure, fixes the playbook (a typo'd module), and previews it. Then **Re-run** to
confirm. (To record a GIF, screen-capture the browser during that step.)

## Development

```bash
make build      # build playforge:dev from source (via the dev override)
make test       # run the full suite inside the image (git + ansible available)
make up / down  # start / stop
make backup     # snapshot ./data before you break something
```

For live code reload while developing, layer the dev override (adds the build
context, bind-mounts `backend/app`, runs uvicorn with `--reload`):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

### Releasing

Version lives in exactly one place: `__version__` in `backend/app/__init__.py`.

1. Bump it and add the matching `## [x.y.z]` section to `CHANGELOG.md`.
2. `git tag vX.Y.Z && git push origin vX.Y.Z`.

If the tag, `__version__` and `CHANGELOG.md` don't agree, the release fails before
anything is pushed to Docker Hub. (That check lives in the workflow, not in CI —
CI runs the suite inside the image, where `CHANGELOG.md` isn't present.)

The `Release` workflow verifies the tag agrees with the code, builds and pushes
`amd64` + `arm64` to Docker Hub, pulls the published image back to check `/health`
answers with the version it just tagged, and then opens the GitHub Release. It
needs one repository secret: `DOCKERHUB_TOKEN`, a Docker Hub access token with
Read/Write (not the account password). The Docker Hub username sits in the
workflow's `env` — it's already public in the image name, so making it a secret
would protect nothing.

The container exposes `GET /health` (DB ping included). The base compose wires
a Docker healthcheck against it, so `docker ps` shows `(healthy)` once the
service is up.

### Lab regression (one command)

Run a full API-level regression for a dockerized VM lab (preflight + multiple
playbook runs + JSON report suitable for CI):

```bash
export PLAYFORGE_USER=<operator> PLAYFORGE_PASSWORD='<password>'   # it signs in first
PROJECT_ID=<your_project_id> make lab-regression
```

Optional knobs:

```bash
PROJECT_ID=<id> \
BASE_URL=http://127.0.0.1:8765 \
INVENTORY_PATH=inventories/lab.ini \
HOST_PATTERN=all \
CHECK_PREFLIGHT=true \
INCLUDE_TARGETS_PREFLIGHT=true \
REQUEST_TIMEOUT_SEC=600 \
PLAYBOOKS_CSV=playbooks/lab_ping.yml,playbooks/lab_file.yml,playbooks/lab_apt.yml \
EXTRA_VARS_JSON='{"some_var":"value"}' \
make lab-regression
```

The command exits non-zero when preflight fails or any run is not `ok`/
`successful`.

The test suite (1000+ cases) runs in CI on every push and PR, with a coverage
floor CI enforces (`make coverage` runs the same gate locally) — see
`.github/workflows/ci.yml`.

## Design notes

- **Air-gap**: no runtime network calls. All UI JS (including the Monaco editor) is
  served from the image, popular Galaxy collections are baked in for `ansible-doc`,
  and AI can run against a local Ollama. Online docs lookup is off by default and
  is the only thing that reaches the internet when you turn it on.
- **Reproducible builds**: Python deps install from `backend/requirements-lock.txt`
  with `--require-hashes`; Monaco is fetched at build time against a pinned
  SHA-256; the baked Ansible collections are pinned to exact versions in
  `backend/collections.yml`. The same git tag produces the same image.
- **No heavy infra**: SQLite (WAL mode), in-process scheduler, direct runner.
  One container.
- Third-party components are listed in [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

## API stability

The HTTP API under `/api` is what the UI itself uses, and it is stable: paths and
response fields do not change or disappear within a major version. New optional
fields and new endpoints can arrive at any time, so parse responses tolerantly.

This is enforced, not just stated. `backend/tests/api_contract.json` records every
operation with its required parameters and body fields, and the suite fails if one
disappears or grows a new requirement. Response field names are held by the API
tests that read them rather than by the snapshot — handlers return plain dicts, so
OpenAPI has no response schema to pin.

There is deliberately no `/api/v1` prefix. The API is consumed by this app's own
frontend and by scripts people write against their own instance, not published as
a separate product; a version segment would be ceremony without an audience. If a
genuinely breaking change ever becomes necessary, it arrives as `/api/v2`
alongside the existing paths, and `/api` keeps working for at least one minor
release after it is announced in the CHANGELOG.

Every call needs a signed-in session (since 2.0.0): post `username` and
`password` to `/login` and send the returned cookie.

`GET /openapi.json` and `/docs` describe the current surface.

## License

Copyright (C) 2026 mar0ls. Playforge is licensed under the **GNU General Public
License v3.0** — see [LICENSE](LICENSE). GPL-3.0 keeps the project compatible with
its core dependencies (`ansible-core`, `ansible-runner`, `ansible-lint`), which are
GPL-3.0 themselves. Forks and redistributed versions must stay open-source under
the same license.
