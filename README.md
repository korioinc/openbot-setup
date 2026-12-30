# openbot-setup

Declarative configuration management for OpenBot. Export local OpenBot agents, channels, MCP servers, workflows, settings, server preferences, skills, and encrypted vault API keys into JSON files, canonically format them with `fmt`, preview diffs with `plan`, and apply changes back to OpenBot.

## Requirements

- Python 3.10 or later
- No third-party Python runtime dependencies
- Platform crypto backend:
  - **macOS**: Uses system CommonCrypto (`/usr/lib/libSystem.B.dylib`) and macOS Keychain (`/usr/bin/security`).
  - **Linux**: Uses OpenSSL `libcrypto` (`libcrypto.so.3`, `libcrypto.so.1.1`, or `libcrypto.so`, required for `obk1` AES-256-GCM; falls back to the `openssl` CLI for `v10`/`v11` CBC), plus `dbus-run-session`, `gnome-keyring-daemon`, and `libsecret-1-0` (installed by OpenBot's Linux server installer) to unlock OpenBot's `v11` GNOME Keyring. Ensure `libssl` / `openssl` is installed in minimal container images.

## Installation

### macOS

#### Homebrew (recommended)

Install from [`korioinc/homebrew-tap`](https://github.com/korioinc/homebrew-tap):

```bash
brew install korioinc/tap/openbot-setup
```

Upgrade to a newer release:

```bash
brew update
brew upgrade openbot-setup
```

#### Alternative (uv, pipx, or source checkout)

If you prefer not to use Homebrew, you can install directly from GitHub with `uv` or `pipx`, or run `bin/openbot-setup` from a local checkout (see the Linux instructions below).

### Linux

`openbot-setup` has no third-party Python dependencies (`dependencies = []`), so installing directly via `uv` or `pipx` is lighter than setting up Homebrew on Linux.

#### Option 1: Install globally with `uv` or `pipx` (recommended)

Using `uv`:

```bash
uv tool install git+https://github.com/korioinc/openbot-setup.git
# Upgrade later:
uv tool upgrade openbot-setup
```

Using `pipx`:

```bash
pipx install git+https://github.com/korioinc/openbot-setup.git
# Upgrade later:
pipx upgrade openbot-setup
```

To pin a specific release tag (for example, `0.1.0`):

```bash
uv tool install git+https://github.com/korioinc/openbot-setup.git@0.1.0
```

> **Note (PEP 668):** Modern Ubuntu and Debian distributions block global `pip install` into the system Python. If neither `uv` nor `pipx` is installed, create a dedicated virtual environment and symlink the executable into `~/.local/bin`:
>
> ```bash
> python3 -m venv ~/.local/share/openbot-setup-venv
> ~/.local/share/openbot-setup-venv/bin/pip install git+https://github.com/korioinc/openbot-setup.git
> mkdir -p ~/.local/bin
> ln -sf ~/.local/share/openbot-setup-venv/bin/openbot-setup ~/.local/bin/openbot-setup
> ```

#### Option 2: Direct `git clone` without a package manager (minimal / air-gapped environments)

[`bin/openbot-setup`](bin/openbot-setup) imports directly from `src/`, so no build step is needed beyond Python 3.10+:

```bash
git clone https://github.com/korioinc/openbot-setup.git ~/.local/share/openbot-setup
mkdir -p ~/.local/bin
ln -sf ~/.local/share/openbot-setup/bin/openbot-setup ~/.local/bin/openbot-setup
```

Make sure `~/.local/bin` is on your `PATH`. To update later:

```bash
git -C ~/.local/share/openbot-setup pull --ff-only
```

#### Option 3: Homebrew on Linux (Linuxbrew)

If Homebrew is already installed on your Linux machine:

```bash
brew install korioinc/tap/openbot-setup
```

#### Linux runtime notes

- **OpenBot data directory**: Resolved from `--openbot-dir`, `OPENBOT_DATA_DIR`, or the official Linux self-hosted server path `<service-user-home>/.config/OpenBot` (using the service user in `/opt/OpenBot/hosted/service-user`, default `openbot` -> `/var/lib/openbot/.config/OpenBot`). For Docker volumes or custom directories, pass `--openbot-dir DIR` or set `OPENBOT_DATA_DIR`.
- **Vault key handling**:
  - **Self-hosted server & container (`v11`)**: Unlocks an isolated read-only copy of `/srv/openbot-hosted/keyrings/login.keyring` (with `<service-user-home>/.config/openbot-hosted/keyring-password`) or container `<home>/.local/share/keyrings/login.keyring` (with `<home>/.config/openbot-container/keyring-password`) via `dbus-run-session` + `gnome-keyring-daemon` and reads the OpenBot Safe Storage key via `libsecret-1.so.0`. Override with `--vault-key` or `OPENBOT_VAULT_KEY` if needed.
  - **Key-file fallback (`obk1`)**: Uses `secret-storage.key` inside the OpenBot data directory; when no keyring is configured during `apply`, it is created with `0600` permissions.
  - **Legacy `v10` payloads**: Uses the Linux basic password (`peanuts`) by default unless overridden with `--vault-key` or `OPENBOT_VAULT_KEY`.
- **Running `apply` as `root`**: New agent workspaces default to `<service-user-home>/OpenBot/Agents` (e.g., `/var/lib/openbot/OpenBot/Agents`), and ownership (`uid:gid`) of updated config files, SQLite sidecars, and workspace files is preserved to match the OpenBot data directory owner.

## Usage

By default, `export`, `fmt`, `plan`, and `apply` read and write configuration files in the **current working directory** and (when accessing local OpenBot state) locate the OpenBot data directory from `OPENBOT_DATA_DIR` or the platform default:

- **macOS**: `~/Library/Application Support/OpenBot`
- **Linux**: `<service-user-home>/.config/OpenBot` (from `/opt/OpenBot/hosted/service-user`, default `/var/lib/openbot/.config/OpenBot`)
- **Windows**: `%APPDATA%\OpenBot`

### Configuration layout

Managed files in the repository directory (see [example/](example/) for a sample layout):

- `agents/<key>/metadata.json` and optional `agents/<key>/AGENTS.md` (manages active recurring schedule routines and active webhook routines—storing only portable `webhook: {"eventType", "filters"}` rules in Git while preserving each machine's `route_id`, `url`, and encrypted signing secret via `.cache/bindings.json` and creating new webhook routes only when absent in the target OpenBot DB; one-time `once` routines and inactive `active: false` routines—such as paused or local-automation callback routines—are excluded from `export`, rejected by `fmt`/`plan`/`apply`, and preserved untouched in OpenBot during `apply`; active backup-model failovers (`usageLimitReturn`) and queued next-turn model switches (`pendingRuntime`) are resolved back to the agent's configured default model during `export`/`plan` and cleared during `apply`; external memory sources (`preferences.memorySource` for Hindsight—including local/self-hosted `url`, `apiKey`, and `bankId`—and Mem0) are managed declaratively alongside their backing OpenBot memory MCP server rows and kept out of `mcp.json`)
- `channels.json` (supports optional `"retryRule"` (`"wait"` default, `"backup"`, `"lead"`), `"parallelLimit"` (`1`–`8`, default `2`), `"assignmentLimit"` (`1`–`64`, default `8`), and `"pinned": true` for pinned sidebar channels; manages active recurring schedule routines and active webhook routines under the same rules as agents)
- `mcp.json` (each server supports `"allowAllAgents": true` for all-agent access or `false` to restrict access to agents listing it in `mcpServers`)
- `server.json` (`skillLimit` stores the per-agent skill limit as `{"limit": 128}` accepting `32`, `64`, `128`, or `256` with default `128`; `contextCompactionSizes` stores per-provider overrides differing from OpenBot's `200000`-token default as `[{"provider", "tokens"}]`, accepting `100000`–`1000000`; legacy `claudeCompactWindow` is accepted and migrated by `fmt`)
- `settings.json` (`sidebarSections` supports nested folders via `parent` plus `agentKeys` and `channelKeys`)
- `vault.json`
- `workflows.json`
- `skills/` (shared skill library synced declaratively; OpenBot built-in and OpenBot-installed skills are left untouched; `export` overwrites differing shared skills in `skills/` from agent workspaces with a warning—picking the most recently modified copy if multiple agents diverge—and copies non-shared workspace skills to `skills/.cache/` without adding them to `metadata.json`; inside a Git repository, `.gitignore`-matched paths within skills such as `__pycache__/`, `*.pyc`, `.venv/`, and `node_modules/` are excluded from `export`, including `skills/.cache/`, and `plan`, and preserved in agent workspaces when `apply` updates a skill)
- `.cache/bindings.json` (tracks local-key-to-OpenBot-ID bindings for your OpenBot data directory, including local webhook routine bindings so existing `route_id`, `url`, and encrypted signing secrets stay intact across updates)

> **Security note:** Exported `vault.json`, `settings.json` (custom provider/agent secrets), `mcp.json` (headers/env values), and `agents/*/metadata.json` (`preferences.memorySource.apiKey`) contain decrypted plaintext secrets. Review before committing to a repository.

### Version and help

```bash
openbot-setup --version
openbot-setup --help
openbot-setup <command> --help
```

### `export`

Export OpenBot SQLite state, settings, server preferences, skills, and decrypted vault keys into JSON files in the target directory. `export` is read-only against the OpenBot data directory and reports `(updated)` or `(already current)`.

```bash
openbot-setup export
openbot-setup export --output ./config --openbot-dir /path/to/OpenBot --vault-key <key>
```

Options:

- `--output DIR`: Target directory for exported files (defaults to the current working directory).
- `--openbot-dir DIR`: Override the OpenBot data directory.
- `--vault-key KEY`: Override the Safe Storage keyring password.

### `fmt`

Canonically sort and format local declarative configuration JSON files (`agents/*/metadata.json`, `channels.json`, `mcp.json`, `server.json`, `settings.json`, `vault.json`, and `workflows.json`) to match `export` output byte-for-byte. `fmt` operates strictly offline against local files and does not require OpenBot data or vault keys.

```bash
openbot-setup fmt
openbot-setup fmt --dir ./config
openbot-setup fmt --check --dir ./config
```

Options:

- `--dir DIR`: Directory containing exported configuration files (defaults to the current working directory).
- `--check`, `-check`: Check whether configuration files are canonically formatted without modifying them (exits `3` if formatting changes are needed).

### `plan`

Preview a read-only diff between your local configuration files and local OpenBot state without modifying either side. Changes are shown with `+` (add), `~` (change), and `-` (destroy), with sensitive fields redacted as `sha256:...` digests. Prints `No changes.` when in sync.

```bash
openbot-setup plan
openbot-setup plan --dir ./config --openbot-dir /path/to/OpenBot --no-color
```

Options:

- `--dir DIR`: Directory containing exported configuration files (defaults to the current working directory).
- `--openbot-dir DIR`: Override the OpenBot data directory.
- `--vault-key KEY`: Override the Safe Storage keyring password.
- `--no-color`, `-no-color`: Disable ANSI colors in output.

### `apply`

Display the plan and apply declarative changes to local OpenBot state. Unless `--auto-approve` is passed, you must type `yes` to confirm before any writes occur.

> **Important:** OpenBot must not be running during `apply`. If an active `openbot-run-marker-v1.json` is detected, `apply` aborts without making changes.
>
> On Linux, stop OpenBot first if it runs as a service or background process:
>
> ```bash
> sudo openbot stop   # or: sudo systemctl stop openbot
> ```

```bash
openbot-setup apply
openbot-setup apply --dir ./config --openbot-dir /path/to/OpenBot
openbot-setup apply --dir ./config --openbot-dir /path/to/OpenBot --auto-approve
```

Options:

- `--dir DIR`: Directory containing exported configuration files (defaults to the current working directory).
- `--openbot-dir DIR`: Override the OpenBot data directory.
- `--vault-key KEY`: Override the Safe Storage keyring password.
- `--auto-approve`, `-auto-approve`: Skip the interactive `yes` approval prompt.
- `--no-color`, `-no-color`: Disable ANSI colors in output.

### Environment variables

- `OPENBOT_DATA_DIR`: Default OpenBot data directory when `--openbot-dir` is omitted.
- `OPENBOT_VAULT_KEY`: Default Safe Storage password when `--vault-key` is omitted.
- `NO_COLOR`, `CI`, `TERM=dumb`: Disable automatic ANSI colors when set (`NO_COLOR` non-empty, `CI` truthy, `TERM=dumb`).

### Exit codes

- `0`: Command succeeded (including `fmt`, passing `fmt --check`, and `plan` with or without changes).
- `1`: Operational failure (cancelled `apply`, vault decryption failure, active OpenBot run marker, validation/plan/apply/export/format error, or filesystem error).
- `2`: Invalid CLI usage or arguments.
- `3`: `fmt --check` found unformatted configuration files.
- `130`: Interrupted (`Ctrl-C`).

## Releasing

1. Update `__version__` in [src/openbot_setup/__init__.py](src/openbot_setup/__init__.py) on `main`.
2. Create and push an unprefixed stable SemVer tag matching `__version__` (for example, `0.1.0`):

```bash
git tag 0.1.0
git push origin 0.1.0
```

Pushing the tag triggers `.github/workflows/release.yml`, which runs the test suite on Python 3.10 and 3.14, builds the wheel and sdist, verifies `openbot-setup --version`, and publishes the GitHub release.
