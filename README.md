# openbot-setup

Declarative configuration management for OpenBot. Export local OpenBot agents, channels, MCP servers, workflows, settings, server preferences, skills, and encrypted vault API keys into JSON files, preview diffs with `plan`, and apply changes back to OpenBot.

## Requirements

- Python 3.10 or later
- No third-party runtime Python dependencies

## Installation

### Homebrew

```bash
brew install korioinc/tap/openbot-setup
```

### Python package

Install from source:

```bash
python3 -m pip install .
openbot-setup --help
```

Or run directly from a local checkout:

```bash
bin/openbot-setup --help
PYTHONPATH=src python3 -m openbot_setup --help
```

## Usage

By default, `export`, `plan`, and `apply` use the current working directory for configuration files and resolve the OpenBot data directory from `OPENBOT_DATA_DIR` or the platform's default OpenBot location. See [example/](example/) for a sample layout.

### Export

```bash
openbot-setup export
openbot-setup export --output ./config --openbot-dir /path/to/OpenBot --vault-key <key>
```

### Plan

```bash
openbot-setup plan
openbot-setup plan --dir ./config --openbot-dir /path/to/OpenBot --no-color
```

### Apply

```bash
openbot-setup apply
openbot-setup apply --dir ./config --openbot-dir /path/to/OpenBot --auto-approve
```

Common flags:

- `--openbot-dir DIR`: Override the OpenBot data directory (`OPENBOT_DATA_DIR`).
- `--vault-key KEY`: Override the Safe Storage keyring password (`OPENBOT_VAULT_KEY`); `obk1` uses `secret-storage.key`.
- `--auto-approve` / `-auto-approve`: Skip interactive approval during `apply`.
- `--no-color` / `-no-color`: Disable ANSI colors in `plan` and `apply` output.

## Releasing

1. Update `__version__` in [src/openbot_setup/__init__.py](src/openbot_setup/__init__.py) on `main`.
2. Create and push an unprefixed stable SemVer tag matching `__version__` (for example, `0.1.0`):

```bash
git tag 0.1.0
git push origin 0.1.0
```

Pushing the tag triggers `.github/workflows/release.yml`, which runs the test suite on Python 3.10 and 3.14, builds the wheel and sdist, verifies `openbot-setup --version`, and publishes the GitHub release.
