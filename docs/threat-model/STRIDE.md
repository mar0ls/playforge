# Playforge threat model (STRIDE)

This document lists, per STRIDE category, what can go wrong with a Playforge
instance, what the code does about it, and what is **not** covered. It reflects
the current code, unreleased changes included. [`SECURITY.md`](../../SECURITY.md) explains the design
decisions; [`model.py`](model.py) holds the data-flow diagram as code.

## Scope

A single container: a FastAPI app, SQLite, an in-process scheduler, one git
repository per project and an encrypted credential store, all under `/data`.
Playbooks run from this container against target hosts over SSH.

```mermaid
flowchart LR
    subgraph users[Users' browsers]
        B[admin / operator / viewer]
    end
    subgraph app[Playforge container]
        W[Web app, API, WebSocket]
        S[Scheduler]
        R[Ansible runs, lint, agent tools]
        D[("/data: app.db, master.key,<br/>credentials, project repos")]
    end
    T[Managed hosts]
    AI[AI provider<br/>cloud, Ollama or vLLM]
    G[Git remotes, Ansible Galaxy]

    B -- TB1: HTTP/WS --> W
    W --> D
    W --> R
    S --> R
    R -- TB2: playbook code vs app data --> D
    R -- TB3: SSH --> T
    W -- TB4: prompts and replies --> AI
    W -- TB5: imports, push, pull, installs --> G
```

### Assets

| Asset | Why it matters |
|---|---|
| Stored credentials and `master.key` | SSH keys and passwords for the managed hosts |
| Ability to start a run | Code execution on the app host and on every reachable target |
| Project repositories | Playbooks, inventories, vault files, run artifacts |
| Accounts and sessions | Decide who may do the two things above |
| Run history and audit log | The record of who did what |

### Actors and assumptions

| Actor | Trust |
|---|---|
| `admin` | Full control |
| `operator` | **Equivalent to shell access** on the app container: may run any playbook |
| `viewer` | Reads every project. There are no per-project permissions |
| Anyone who can reach the port | Untrusted; reaches only sign-in, first-run setup and the health check |
| Imported repository, model reply, managed host output | Untrusted input |

The host running Docker and whoever administers it are trusted. TLS is provided
by a reverse proxy that you set up; the app itself serves plain HTTP.

## S: Spoofing

| # | Threat | Mitigation in place | Residual risk |
|---|---|---|---|
| S1 | Guessing passwords | Password rules, scrypt, equal timing for unknown users, lockout after 5 failures | Lockout is per client address and held in memory; behind a proxy it is global |
| S2 | Forging a session cookie | HMAC with a key derived from `master.key`, `HttpOnly`, `SameSite=Lax` | Anyone who reads `master.key` can forge sessions |
| S3 | Reusing a stolen cookie | 7-day expiry; logout, password change, disabling and deleting revoke every session of the account | A stolen cookie works until one of those happens |
| S4 | Claiming a fresh install | Nothing is reachable before the first account, and `/setup` needs a one-time token from the container log | |
| S5 | Impersonating a target host | SSH host-key checking is on in new projects | A project's `ansible.cfg` can turn it off |
| S6 | Intercepting passwords or cookies in transit | TLS at your reverse proxy; the cookie is `Secure` when the request or `X-Forwarded-Proto` says HTTPS | **The app has no TLS of its own** |

## T: Tampering

| # | Threat | Mitigation in place | Residual risk |
|---|---|---|---|
| T1 | Cross-site requests changing state | Origin / `Sec-Fetch-Site` check, signed CSRF token, Origin check on the WebSocket | A request with neither header is accepted (scripts, `curl`) |
| T2 | Injected script in the UI | Model and file text is HTML-escaped before Markdown rendering; CSP nonce; project ids validated on page routes | CSP keeps `'unsafe-eval'` for Alpine, so markup injection into an Alpine attribute would execute |
| T3 | Writing or reading outside a project through a path | Paths resolved and confined, run playbook and inventory included; run options are passed as single arguments; zip entries checked | A playbook itself can still read what the app user can (see I2) |
| T4 | Malicious clone URL (`ext::`, `file://`) | Scheme allow-list for clone and remote | |
| T5 | Prompt injection makes the agent change things | Write and destructive tools are opt-in per request; state-changing tools are audited | Once allowed, the agent acts without per-step confirmation |
| T6 | Editing data at rest | Project changes are git commits; secrets are Fernet-sealed | Anyone with write access to `/data` can rewrite history, database and audit log |
| T7 | Tampered or vulnerable dependencies | Hash-locked Python packages (`pip-audit` clean at the last update), checksum-pinned Monaco | Galaxy collections baked into the image or installed per project are not hash-pinned |

## R: Repudiation

| # | Threat | Mitigation in place | Residual risk |
|---|---|---|---|
| R1 | "I did not run that" | Runs store the user id | Scheduled runs have no user |
| R2 | "I did not read that secret" | Audit of vault views and of credentials used by runs | |
| R3 | "I did not change that" | Audit of account changes, AI configuration and agent actions | **Sign-ins, credential edits, schedule changes and file edits are not audited**; git commits are authored "Playforge", not the user |
| R4 | Losing the trail | Failed audit writes are logged | Kept in the same database, capped at 50,000 rows, not shipped off-box |

## I: Information disclosure

| # | Threat | Mitigation in place | Residual risk |
|---|---|---|---|
| I1 | Reading stored credentials over the API | Never returned; encrypted at rest | The key sits next to the data unless `ANSIBLE_GUI_MASTER_KEY` is set |
| I2 | A run reads `/data` | Optional run isolation (bubblewrap) | **Off by default**: an operator's playbook can read `master.key` and so every credential, although the role lacks `secrets` |
| I3 | Reading files outside the project | File, Galaxy and inventory paths are confined, links are resolved first; local import refuses the data directory except `/data/import` | **`import from path` can copy any other directory the app user can read** (needs `write`) |
| I4 | Secrets generated by a run end up in git | Per-project "protect secrets" option, applied to manual and scheduled runs | Off by default; matches by file name only |
| I5 | A viewer reads sensitive project content | Vault-encrypted content stays encrypted | **A viewer sees every project**, including plaintext secrets committed to it |
| I6 | Project content sent to an AI provider | You choose the provider; local models keep data on your network | Cloud providers receive prompts; a plain-HTTP model server is readable on the network |
| I7 | Git tokens leaking | Not stored; removed from error messages | Visible in the container's process list while git runs |
| I8 | Backups | Archive created `0600` | **Contains `master.key` in plaintext**; encrypt it |

## D: Denial of service

| # | Threat | Mitigation in place | Residual risk |
|---|---|---|---|
| D1 | Zip bomb | Caps on upload size, expanded size and entry count | Git clone and local import have no size cap |
| D2 | Long or many runs | Runs stop after 60 minutes and at most 4 execute at once, the rest queue; a run can be cancelled | No request rate limit; one user can fill the queue |
| D3 | Disk filling up | Audit log is capped | Run history and repositories grow without limit |
| D4 | Agent looping | At most 15 steps per request, provider timeout | |

## E: Elevation of privilege

| # | Threat | Mitigation in place | Residual risk |
|---|---|---|---|
| E1 | Calling an endpoint above your role | One capability table, unmapped routes denied, tested against the route list | |
| E2 | A viewer executes project code through lint | Lint requires `run` | |
| E3 | An imported repository executes code when a file is merely opened | `ansible-lint` runs in a Landlock sandbox: project read-only, no access to `/data` or other processes, scrubbed environment, no TCP. Without Landlock lint is refused. Inventory preview refuses executable files | UDP and named Unix sockets (a mounted SSH agent) stay reachable; on kernels before 6.7 TCP does too, and before 6.12 the code can signal the app process |
| E4 | Playbook breaks out to the app | Runs as uid 1000; optional isolation | Without isolation a run is the app |
| E5 | Container escape | Non-root process | Run isolation needs `seccomp=unconfined`; the `docker`/`podman` mechanism needs the engine socket, which is root on the host |
| E6 | Server-side requests to internal addresses | Provider URL is admin-only | An operator can make the server fetch internal URLs through git |

## What to do on your instance

1. Keep the setup token in the container log private until the administrator
   exists.
2. Put a TLS reverse proxy in front; do not expose the app to the internet.
3. Import only repositories you trust: running one of its playbooks runs its code.
4. Set `ANSIBLE_GUI_MASTER_KEY` from a secret store, and encrypt backups.
5. Turn on run isolation if operators should not reach stored credentials, after
   weighing E5.
6. Give `viewer` accounts only to people who may read every project.

## Open items

In suggested order: R3 (wider audit), D1 (size cap for git and local import),
I3 (restrict local import to `/data/import`).

Update this file when a data flow or a role changes.
