# ScreenConnect API

A Claude/Cowork plugin for querying and managing ScreenConnect sessions.

Query and lightly manage ScreenConnect (ConnectWise Control) sessions from Claude/Cowork, via the RESTful API Manager extension. No MCP server or hosting required - this is a skill (SKILL.md + Python scripts) that calls the extension's HTTP endpoint directly from the sandbox each time it runs. Python 3 standard library only - nothing to `pip install`.

## Scope

- Reads: session lookup by name, serial, or ID; full session details with event history; uptime from LastBootTime; `online` to see which machines (all, or a list you give it) are connected
- Commands: `run <id> "<command>"` sends a command and waits for its output. The remote exit code becomes the script's exit code. cmd by default on Windows, `sh` on Mac/Linux, `--shell powershell` supported. `--file <path>` (or `-` for stdin) sends a script file as written, with no shell quoting in the way; PowerShell scripts can declare `param()` and take arguments after `--`.
- `run-many` runs one command across a list of machines, paced, with a per-machine summary
- `push` copies a file (up to a few MB) to a Windows, Linux or Mac endpoint in chunks and verifies its SHA-256 there
- `run --detach` starts a long job as a one-off SYSTEM scheduled task on a Windows endpoint; `job` reads its log and exit code, waits for it, or cleans it up
- A denylist of risky commands (disk, deletion, restarts, accounts, disabling Defender or the firewall, enabling RDP, clearing logs, and more), each overridable per category with `--allow <category>` once the operator has confirmed
- A local audit log of what was sent where, recording hashes, never command text
- Actions (confirm-first): add note, send on-screen message, rename session, update custom properties
- Read-only diagnostic playbooks (`diag.py`): event logs, sound, OneDrive, network, health, memory, drivers, battery
- Chat transcript retrieval
- Blocked by client: CreateSession

ScreenConnect is the only system this touches. There are no ticketing, database, or other third-party integrations, and the only credential it needs is the one below.

## One-time setup on ScreenConnect

1. In ScreenConnect, go to **Admin > Extensions**.
2. Install (or confirm installed) the **RESTful API Manager** extension - GUID `2d558935-686a-4bd0-9991-07539f5fe749`. This is the standard marketplace extension, so this GUID should match on any ScreenConnect instance.
3. Open its settings and set **RESTfulAuthenticationSecret** to a new, strong shared secret. Treat this like a master password: it authorizes every method the extension exposes, including remote command execution.
4. If **RESTfulAllowedOrigin** is set, note the value - you'll need it in the config below.

## Configuration

You need two values: your instance URL and the `RESTfulAuthenticationSecret` from the step above. There are three ways to supply them, in the order most people will want them.

### 1. Plugin user config (easiest)

If you installed this as a plugin, the client prompts for **ScreenConnect URL** and **RESTful API secret** when you enable it. The secret is masked and kept in the OS keychain (or `~/.claude/.credentials.json`), not in this repo and not in your settings file. A `SessionStart` hook (`hooks/write-config.py`) writes those values to `~/.config/screenconnect/screenconnect-config.json` with mode 0600 at the start of each session, which is what the skill actually reads. Nothing else to do.

To change them later, edit the plugin's configuration in your client and start a new session.

### 2. Just tell Claude

If no config exists, every command exits with a "not configured yet" message that tells Claude to ask you for the URL and secret and then run:

```bash
python3 skills/screenconnect/scripts/sc.py setup --url https://<your-instance>.screenconnect.com --secret <secret>
```

`setup` verifies the credentials against your instance before it writes anything, then saves them to `~/.config/screenconnect/screenconnect-config.json` (mode 0600). Add `--origin <value>` if `RESTfulAllowedOrigin` is set, `--path <file>` to write elsewhere, `--no-verify` to skip the check.

### 3. By hand (env vars or a config file)

For CI, cron, or a serverless runner, set `SC_URL` and `SC_AUTH_SECRET` (plus optional `SC_EXTENSION_ID`, `SC_ORIGIN`). Or write the file yourself:

```json
{
  "url": "https://<your-instance>.screenconnect.com",
  "extension_id": "2d558935-686a-4bd0-9991-07539f5fe749",
  "auth_secret": "<the RESTfulAuthenticationSecret you set above>"
}
```

(Template at `config-templates/screenconnect-config.example.json`.) Add `"origin": "<value>"` if `RESTfulAllowedOrigin` is set on the extension.

**Config discovery order** (`scripts/sc.py`, first match wins):

1. `SC_URL` + `SC_AUTH_SECRET` env vars (+ optional `SC_EXTENSION_ID`, `SC_ORIGIN`)
2. `CLAUDE_PLUGIN_OPTION_SC_*` - plugin user config, when the host exports it
3. `SC_CONFIG` env var - path to a `screenconnect-config.json` file
   (the file may be [SOPS](https://github.com/getsops/sops)-encrypted, e.g. from a repo that commits its `Configs/` encrypted: sc.py decrypts it in memory with the `sops` CLI, which finds its key through `SOPS_AGE_KEY`, `SOPS_AGE_KEY_FILE` or `SOPS_AGE_KEY_CMD`)
4. Any mounted `*/mnt/Configs/screenconnect-config.json` (the Cowork folder-mount convention - connect a folder containing this file)
5. `~/.config/screenconnect/screenconnect-config.json` - what `setup` and the hook write

## Network access

The skill calls your ScreenConnect instance over HTTPS from wherever it runs, so
that environment has to be able to reach the host.

Inside Cowork, it often can't. Cowork sessions send outbound traffic through an
egress proxy with an allowlist, and a private ScreenConnect instance is not on
it. Both the cloud session and the desktop VM are affected. The symptom is a
failure at connect time, before anything reaches ScreenConnect:

```
ERROR: nothing reached the instance, so the secret was never tested.
  could not reach https://example.screenconnect.com - Tunnel connection failed: 403 Forbidden
```

That is the sandbox, not your secret. `setup` distinguishes the two: a blocked
host reports as above, while a bad secret reports the status the instance
actually returned.

Options:

1. **Allowlist the host.** On Team and Enterprise plans, Organization settings >
   Capabilities > Code execution controls network egress. Add your ScreenConnect
   domain there. Note that as of September 2026 there are open reports of this
   setting not being applied to Cowork sessions, so confirm it took effect rather
   than assuming.
2. **Run the scripts directly.** They are plain Python 3 with no dependencies, so
   they work from an ordinary terminal on a machine that can reach your instance:

   ```bash
   cd path/to/sc-remote-endpoint-ops-toolkit
   python3 skills/screenconnect/scripts/sc.py setup --url <instance> --secret '<secret>'
   python3 skills/screenconnect/scripts/sc.py GetSessionsByName "DESKTOP-ABC123"
   ```

   Quote the secret in single quotes. Shared secrets frequently contain `&`, `!`
   or `$`, which the shell will otherwise interpret.

3. **Drive the scripts through a local shell MCP server.** Web search, web fetch
   and MCP tools are not subject to the egress allowlist, and a shell MCP server
   such as Desktop Commander runs on your own machine rather than in the sandbox.
   If that machine has a clone of this repo and its own config, Claude can run the
   scripts there from inside a session, which gets you the conversational workflow
   without the allowlist. The machine has to be on and its MCP server connected.

If the restriction turns out to be permanent in your environment, an MCP server is
the shape that reaches a private instance from inside a session by design.

## Installing as a Cowork/Claude Code plugin

This repo is set up as its own plugin marketplace (`.claude-plugin/marketplace.json`), so it installs directly from GitHub, no zip file, no manual copying.

**In Cowork:**

1. Open **Customize** in the sidebar, then **Plugins**.
2. Select **Add marketplace** and enter `matt-taylor-tech/sc-remote-endpoint-ops-toolkit`.
3. Install **sc-remote-endpoint-ops-toolkit** from that marketplace.

**In Claude Code (CLI):**

```
/plugin marketplace add matt-taylor-tech/sc-remote-endpoint-ops-toolkit
/plugin install sc-remote-endpoint-ops-toolkit@sc-remote-endpoint-ops-toolkit
```

Either way, you still need the config step above (`screenconnect-config.json` or `SC_URL`/`SC_AUTH_SECRET`) before the skill can actually reach your ScreenConnect instance - installing the plugin only adds the skill, it doesn't prompt for or store the secret.

## Scripting with sc.py

On Windows, run the scripts with `python` (or `py -3`); `python3` is often missing there.

### Setup diagnostics

`sc.py doctor` reports the installed toolkit version and the configuration source
selected by the normal discovery order. It tests a read-only API request and
reports connectivity, proxy tunnel, and API access failures separately. Use
`sc.py doctor --local-only` to check configuration without a network request.
Both modes leave configuration files untouched and omit credential values.
Missing or invalid configuration and unsuccessful API checks exit with code 255.

### Structured Windows health checks

`diag.py health <target> --json` emits one JSON object with `schema_version`,
`check`, `target`, `collected_at` in UTC, an overall `status`, and a `probes`
object. Each probe reports `ok`, `unavailable`, or `failed`. A completed
`ok` probe has a `data` object with its observations, such as available memory
in bytes or the pending-reboot flags. The probe status describes collection
success. Inspect the data for the observed health of the endpoint.

The command exits 0 for both `ok` and `partial` reports. A collection failure
exits nonzero, sets `collected_at` to null, and marks uncollected probes
`not_collected`. If the endpoint returns a report and every probe fails or is
unavailable, the command preserves those statuses and exits nonzero. The text
playbook remains the default.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0-123 | The remote command's own exit code (0 when it can't be determined, for example when the script ends with `exit`) |
| 2 | Usage error |
| 124 | Timed out, or the agent killed the command (raise `--timeout`, or use `--detach`) |
| 125 | Target not found, offline, ambiguous, or disconnected while the command ran |
| 126 | Refused by the denylist |
| 255 | Config, network or API error |

`run-many` and `online` exit 0 when every target succeeded and 1 otherwise.

### Quoting

A command given on the command line passes through your local shell, and some shells (and some tool wrappers) eat backslashes, so `\\server\share` can arrive as `\server\share`. Put anything with backslashes, quotes or several lines in a file and use `--file`.

### Rate limits

Reads are retried with backoff on 429/502/503/504, and a session lookup that comes back empty is retried before `sc.py` reports "not found", because a busy instance can answer that way. Commands are never re-sent on an ambiguous failure, so nothing runs twice. For many machines, use `run-many` rather than a tight loop.

### Audit log

Every command-sending action (run, run-many, push, detach, job cleanup, and raw action methods) appends a JSON line to `~/.config/screenconnect/audit.log`: time, target, session, the SHA-256 and length of what was sent, and the result. Command text and output are never written, because they can contain secrets. Set `SC_AUDIT_LOG=<path>` to move it or `SC_AUDIT_LOG=off` to turn it off. Keep in mind that ScreenConnect itself stores every command and its output in the session's event history on the server.

`sc.py audit list` reads that log locally without ScreenConnect configuration.
Use `--target` to match a recorded target, session name, or session ID,
`--action` to match the action, and `--result` to match a status or numeric exit
code. Matches are exact and case-insensitive. `--since` and `--until` are
inclusive ISO 8601 bounds. Dates and times without an offset are interpreted
as UTC, and a date starts at midnight. Use `--json` for JSON Lines output.
Missing and disabled logs return no rows. Malformed records are skipped with
a count on stderr.

## Notes

- Auth is a single shared-secret header (`CTRLAuthHeader`). It authorizes every method on the extension - there is no per-user or read-vs-write scoping at the ScreenConnect API layer. Anyone who can reach this config can run commands on any session. Store the secret like any other credential (not in source control, restrict who can read the config file).
- `CreateSession` is blocked client-side by `sc.py`; everything else the extension exposes is reachable, gated by the plugin's own denylist (which also covers raw `SendCommandToSession` calls) and confirm-first guidance in SKILL.md. The denylist matches command text, so it's a safety net for mistakes, not a security boundary against someone who holds the secret.
- The plugin never uses text read off a machine as command input - commands must come from the operator in chat. Keep that discipline if you extend this.
- Not included: a company-specific "can't print" network-triage check that existed in the source environment. It depended on that org's internal network documentation and a printer-asset inventory. See `skills/screenconnect/SKILL.md` for the pattern if you want to build an equivalent for your own site inventory.

## Design notes

`ARCHITECTURE.md` records why this is a skill with standalone scripts rather than
an MCP server, what the tradeoff costs, and what would change the decision.

## Trademark

ScreenConnect and ConnectWise are trademarks of ConnectWise, LLC. This is an independent, unofficial project. It is not affiliated with, endorsed by, sponsored by, or supported by ConnectWise, and the name is used only to describe the product this plugin talks to.
