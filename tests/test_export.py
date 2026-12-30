from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

from openbot_setup import __version__
from openbot_setup.bindings import binding_path, load_binding_cache, load_bindings, write_bindings
from openbot_setup.domain import WebhookRoutineBinding
from openbot_setup.constants import (
    AGENTS_DIRNAME,
    AGENT_INSTRUCTIONS_FILENAME,
    AGENT_METADATA_FILENAME,
    CUSTOM_PROVIDERS_FILENAME,
    MANAGED_EXPORT_FILES,
    MCP_ACCESS_FILENAME,
    OPENBOT_DB_FILENAME,
    SECRET_STORAGE_KEY_FILENAME,
    SERVER_PREFERENCE_FILES,
    SIDEBAR_LAYOUT_FILENAME,
    SIDEBAR_PINS_FILENAME,
    VAULT_FILENAME,
    WORKFLOW_BUILDER_AGENT_ID,
)
from openbot_setup.domain import ResourceBinding
from openbot_setup.export import export_openbot
from openbot_setup.planning import plan_openbot
from openbot_setup.safe_storage import SafeStorageResolver, encrypt_obk1_base64
from test_openbot_db import create_empty_v73_db, create_fixture_db

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI_BIN = PROJECT_ROOT / "bin" / "openbot-setup"


def _encrypt_host_secret(plaintext: str, password: str) -> str:
    return SafeStorageResolver(password).encrypt_base64(plaintext, "test-seed")


def _seed_full_openbot_dir(data_dir: Path, encrypt_fn: Callable[[str], str]) -> None:
    db_path = data_dir / OPENBOT_DB_FILENAME
    create_fixture_db(db_path)

    ws_a = data_dir / "workspaces" / "agent-a"
    skill_dir = ws_a / ".agents" / "skills" / "sample-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# sample-skill\n", encoding="utf-8")

    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-a'",
        (
            json.dumps(
                {
                    "id": "agent-a",
                    "name": "Agent A",
                    "title": "Title A",
                    "description": "Desc A",
                    "avatarSeed": "seed-a",
                    "avatarHue": 30,
                    "provider": "pi",
                    "model": "local/gpt-test",
                    "reasoningEffort": "high",
                    "notifications": True,
                    "access": "full",
                    "computerUse": True,
                    "threadId": None,
                    "workspacePath": str(ws_a),
                    "preview": "No messages yet",
                    "updatedAt": "2026-12-05T01:00:00Z",
                    "avatarUrl": None,
                    "backupModels": {"automatic": True, "order": []},
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    vault_record = {
        "logins": [{"id": "l1", "website": "https://example.com", "username": "u", "password": "secret"}],
        "cards": [],
        "contacts": [],
        "apiKeys": [
            {"id": "k1", "name": "SHARED_API_KEY", "key": "shared-secret-value", "notes": "", "agents": []},
            {
                "id": "k2",
                "name": "AGENT_A_KEY",
                "key": "agent-a-secret-value",
                "notes": "",
                "agents": ["agent-a"],
            },
        ],
    }
    (data_dir / VAULT_FILENAME).write_text(
        json.dumps(
            {
                "version": 1,
                "record": encrypt_fn(json.dumps(vault_record)),
            }
        ),
        encoding="utf-8",
    )
    (data_dir / CUSTOM_PROVIDERS_FILENAME).write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {
                        "id": "local",
                        "name": "custom-provider",
                        "baseUrl": "http://provider.example.com/v1",
                        "models": [{"id": "gpt-test", "name": "gpt-test"}],
                        "harness": "pi",
                        "secret": encrypt_fn(
                            json.dumps({"apiKey": "provider-api-key", "headers": []}),
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (data_dir / SIDEBAR_PINS_FILENAME).write_text(
        json.dumps(
            {
                "version": 1,
                "members": {
                    "owner": {
                        "items": [
                            {"kind": "agent", "id": "agent-a"},
                            {"kind": "channel", "id": "ch-1"},
                        ],
                        "updatedAt": "2026-12-05T00:00:00Z",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (data_dir / SIDEBAR_LAYOUT_FILENAME).write_text(
        json.dumps(
            {
                "version": 2,
                "revision": 1,
                "sections": [{"id": "11111111-1111-4111-8111-111111111111", "name": "Core"}],
                "order": ["people", "unassigned", "11111111-1111-4111-8111-111111111111"],
                "agentAssignments": {"agent-a": "11111111-1111-4111-8111-111111111111"},
                "agentOrder": ["agent-a"],
            }
        ),
        encoding="utf-8",
    )


class ExportCliTests(unittest.TestCase):
    def _run_cli(self, args: list[str], cwd: Path, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(CLI_BIN), *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _assert_expected_export(
        self,
        out_dir: Path,
        openbot_dir: Path | None = None,
    ) -> None:
        for filename in MANAGED_EXPORT_FILES:
            target = out_dir / filename
            self.assertTrue(target.is_file(), f"missing {filename}")
            raw = target.read_text(encoding="utf-8")
            self.assertTrue(raw.endswith("\n"))

        self.assertFalse((out_dir / "env.json").exists())
        self.assertFalse((out_dir / "agents.json").exists())

        agents_dir = out_dir / AGENTS_DIRNAME
        self.assertTrue(agents_dir.is_dir())
        self.assertEqual(
            sorted(p.name for p in agents_dir.iterdir() if not p.name.startswith(".")),
            ["agent-a", "agent-b"],
        )
        agent_a = json.loads((agents_dir / "agent-a" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
        agent_b = json.loads((agents_dir / "agent-b" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
        self.assertNotIn("key", agent_a)
        self.assertNotIn("key", agent_b)
        self.assertEqual(agent_a["name"], "Agent A")
        self.assertEqual(agent_b["name"], "Agent B")
        self.assertFalse((agents_dir / "agent-a" / AGENT_INSTRUCTIONS_FILENAME).exists())
        self.assertFalse((agents_dir / "agent-b" / AGENT_INSTRUCTIONS_FILENAME).exists())
        self.assertNotIn("memories", agent_a)
        self.assertEqual(agent_a["skills"], [])
        self.assertTrue(
            (out_dir / "skills" / ".cache" / "agent-a" / "skills" / "sample-skill" / "SKILL.md").is_file()
        )
        self.assertEqual(agent_a["preferences"]["apiKeyNames"], ["AGENT_A_KEY"])
        self.assertTrue(agent_a["preferences"]["pinned"])

        channels = json.loads((out_dir / "channels.json").read_text(encoding="utf-8"))
        self.assertEqual(len(channels), 1)
        self.assertNotIn("memories", channels[0])
        self.assertEqual(channels[0]["members"], ["agent-a"])
        self.assertEqual(channels[0]["lead"], "agent-a")
        self.assertTrue(channels[0]["pinned"])

        mcp = json.loads((out_dir / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(len(mcp), 1)
        self.assertEqual(mcp[0]["name"], "custom-mcp")

        workflows = json.loads((out_dir / "workflows.json").read_text(encoding="utf-8"))
        self.assertEqual(len(workflows), 1)
        self.assertEqual(workflows[0]["title"], "Sample Workflow")
        self.assertEqual(
            workflows[0]["graph"]["nodes"][1]["fields"]["agentId"],
            "agent-a",
        )

        settings = json.loads((out_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertNotIn("mcpServers", settings)
        self.assertNotIn("workflows", settings)
        self.assertEqual(
            settings["sidebarSections"],
            [{"name": "Core", "agentKeys": ["agent-a"], "channelKeys": []}],
        )
        self.assertEqual(settings["customProviders"][0]["needsApiKey"], True)
        self.assertEqual(settings["customProviders"][0]["apiKey"], "provider-api-key")
        self.assertEqual(settings["customProviders"][0]["headers"], [])
        self.assertEqual(len(settings["routineFlows"]), 1)
        self.assertEqual(settings["routineFlows"][0]["fromAgentKey"], "agent-a")
        self.assertEqual(settings["routineFlows"][0]["toAgentKey"], "agent-b")
        self.assertEqual(
            settings["routineFlowPositions"],
            [{"agentKey": "agent-a", "nodeKey": "agent:agent-b", "x": 120.5, "y": 240.0}],
        )

        server = json.loads((out_dir / "server.json").read_text(encoding="utf-8"))
        self.assertNotIn("serverIdentity", server)
        self.assertNotIn("channels", server)
        self.assertEqual(server["promptCacheTtl"], "5m")
        self.assertEqual(server["skillLimit"], {"limit": 128})

        vault_data = json.loads((out_dir / "vault.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(vault_data.keys()),
            {"logins", "cards", "contact_info", "api_keys"},
        )
        self.assertEqual(len(vault_data["logins"]), 1)
        self.assertEqual(vault_data["logins"][0]["website"], "https://example.com")
        self.assertEqual(vault_data["cards"], [])
        self.assertEqual(vault_data["contact_info"], [])
        self.assertEqual(
            vault_data["api_keys"],
            {
                "AGENT_A_KEY": "agent-a-secret-value",
                "SHARED_API_KEY": "shared-secret-value",
            },
        )

        if openbot_dir is not None:
            bpath = binding_path(out_dir)
            self.assertTrue(bpath.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(bpath.stat().st_mode), 0o600)
            bindings = load_bindings(out_dir, openbot_dir)
            by_type_key = {(b.resource_type, b.key): b.remote_id for b in bindings}
            self.assertEqual(by_type_key[("agent", "agent-a")], "agent-a")
            self.assertEqual(by_type_key[("agent", "agent-b")], "agent-b")
            self.assertEqual(by_type_key[("channel", "ch-1")], "ch-1")
            self.assertEqual(by_type_key[("mcp", "custom-mcp")], "mcp-1")
            self.assertEqual(by_type_key[("workflow", "Sample Workflow")], "wf-1")

    def test_version_and_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res_ver = self._run_cli(["--version"], Path(tmp))
            self.assertEqual(res_ver.returncode, 0)
            self.assertIn(f"openbot-setup {__version__}", res_ver.stdout)

            res_help = self._run_cli(["export", "--help"], Path(tmp))
            self.assertEqual(res_help.returncode, 0)
            self.assertIn("--openbot-dir", res_help.stdout)

    def test_e2e_export_idempotent_and_preserves_unmanaged_files(self) -> None:
        password = "e2e-vault-password"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            out_dir = root / "repo-export"
            out_dir.mkdir()
            keep_file = out_dir / "README.md"
            keep_file.write_text("# unmanaged\n", encoding="utf-8")

            res1 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir)],
                cwd=root,
                env_extra={"OPENBOT_VAULT_KEY": password},
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertIn("(updated)", res1.stdout)
            self.assertIn("cached_skills=1,", res1.stdout)

            self._assert_expected_export(out_dir, data_dir)
            self.assertEqual(keep_file.read_text(encoding="utf-8"), "# unmanaged\n")

            res2 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("(already current)", res2.stdout)

    def test_reexport_preserves_bound_agent_key_when_db_name_changes(self) -> None:
        password = "rename-vault-password"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            out_dir = root / "repo-export"
            out_dir.mkdir()

            res1 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            raw_json = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'").fetchone()[0]
            )
            raw_json["name"] = "Renamed Agent"
            conn.execute(
                "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-a'",
                (json.dumps(raw_json),),
            )
            conn.commit()
            conn.close()

            res2 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            agent_a = json.loads(
                (out_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8")
            )
            self.assertEqual(agent_a["name"], "Renamed Agent")
            bindings = load_bindings(out_dir, data_dir)
            bound_a = next(b for b in bindings if b.resource_type == "agent" and b.key == "agent-a")
            self.assertEqual(bound_a.last_known_name, "Renamed Agent")

    def test_export_rejects_mismatched_bindings_openbot_dir(self) -> None:
        password = "mismatch-vault-password"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            other_dir = root / "other-openbot"
            other_dir.mkdir()
            out_dir = root / "repo-export"
            out_dir.mkdir()
            write_bindings(
                out_dir,
                other_dir,
                (ResourceBinding("agent", "agent-a", "agent-a", "Agent A"),),
            )

            res = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("belongs to OpenBot directory", res.stderr)
            self.assertFalse((out_dir / AGENTS_DIRNAME).exists())

    def test_export_includes_shared_skills_and_ignores_unshared_and_locked_skills(self) -> None:
        password = "skills-export-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            ws_shared = ws_a / ".agents" / "skills" / "shared-tool"
            ws_shared.mkdir(parents=True)
            (ws_shared / "SKILL.md").write_text("# workspace copy\n", encoding="utf-8")

            ws_locked = ws_a / ".agents" / "skills" / "x-research"
            ws_locked.mkdir(parents=True)
            (ws_locked / "SKILL.md").write_text("# openbot installed\n", encoding="utf-8")
            (ws_a / ".openbot").mkdir(parents=True)
            (ws_a / ".openbot" / "skills-lock.json").write_text(
                json.dumps({"version": 1, "skills": {"id-x": {"slug": "x-research"}}}),
                encoding="utf-8",
            )

            out_dir = root / "repo-export"
            shared_skill = out_dir / "skills" / "category-a" / "shared-tool"
            shared_skill.mkdir(parents=True)
            (shared_skill / "SKILL.md").write_text("# library copy\n", encoding="utf-8")

            locked_named_shared = out_dir / "skills" / "category-a" / "x-research"
            locked_named_shared.mkdir(parents=True)
            (locked_named_shared / "SKILL.md").write_text("# shared x-research\n", encoding="utf-8")

            res = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(
                "warning: managed skill 'shared-tool' in agent 'agent-a' differs from library copy; "
                "library copy overwritten",
                res.stderr,
            )
            self.assertIn("cached_skills=2,", res.stdout)

            agent_a = json.loads(
                (out_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8")
            )
            self.assertEqual(agent_a["skills"], ["shared-tool"])
            self.assertEqual(
                (shared_skill / "SKILL.md").read_text(encoding="utf-8"),
                "# workspace copy\n",
            )
            self.assertEqual(
                (locked_named_shared / "SKILL.md").read_text(encoding="utf-8"),
                "# shared x-research\n",
            )
            cache_agent_skills = out_dir / "skills" / ".cache" / "agent-a" / "skills"
            self.assertFalse((cache_agent_skills / "shared-tool").exists())
            self.assertTrue((cache_agent_skills / "sample-skill" / "SKILL.md").is_file())
            self.assertEqual(
                (cache_agent_skills / "x-research" / "SKILL.md").read_text(encoding="utf-8"),
                "# openbot installed\n",
            )

            res_repeat = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_repeat.returncode, 0, res_repeat.stderr)
            self.assertIn("(already current)", res_repeat.stdout)
            self.assertEqual(res_repeat.stderr, "")

            ws_shared_claude = ws_a / ".claude" / "skills" / "shared-tool"
            ws_shared_claude.mkdir(parents=True)
            (ws_shared_claude / "SKILL.md").write_text("# workspace copy\n", encoding="utf-8")
            self.assertEqual(
                plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            shutil.rmtree(out_dir / "skills" / ".cache")
            self.assertEqual(
                plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

    def test_export_overwrites_library_skill_tree_preserves_modes_and_reports_updated(self) -> None:
        password = "skills-overwrite-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            ws_shared = ws_a / ".agents" / "skills" / "shared-tool"
            ws_shared.mkdir(parents=True)
            (ws_shared / "SKILL.md").write_text("# v1\n", encoding="utf-8")

            out_dir = root / "repo-export"
            shared_skill = out_dir / "skills" / "nested" / "group" / "shared-tool"
            shared_skill.mkdir(parents=True)
            (shared_skill / "SKILL.md").write_text("# v1\n", encoding="utf-8")
            (shared_skill / "stale.txt").write_text("remove me\n", encoding="utf-8")

            unused_skill = out_dir / "skills" / "nested" / "unused-skill"
            unused_skill.mkdir(parents=True)
            (unused_skill / "SKILL.md").write_text("# untouched\n", encoding="utf-8")

            (ws_shared / "stale.txt").write_text("remove me\n", encoding="utf-8")
            res1 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertEqual(res1.stderr, "")

            (ws_shared / "SKILL.md").write_text("# v2\n", encoding="utf-8")
            (ws_shared / "stale.txt").unlink()
            (ws_shared / ".DS_Store").write_bytes(b"ignored")
            script_path = ws_shared / "scripts" / "run.sh"
            script_path.parent.mkdir(parents=True)
            script_path.write_text("#!/bin/sh\necho v2\n", encoding="utf-8")
            if os.name == "posix":
                os.chmod(script_path, 0o755)

            res2 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("(updated)", res2.stdout)
            self.assertIn(
                "warning: managed skill 'shared-tool' in agent 'agent-a' differs from library copy; "
                "library copy overwritten",
                res2.stderr,
            )
            self.assertEqual((shared_skill / "SKILL.md").read_text(encoding="utf-8"), "# v2\n")
            self.assertFalse((shared_skill / "stale.txt").exists())
            self.assertFalse((shared_skill / ".DS_Store").exists())
            lib_script = shared_skill / "scripts" / "run.sh"
            self.assertEqual(lib_script.read_text(encoding="utf-8"), "#!/bin/sh\necho v2\n")
            if os.name == "posix":
                self.assertTrue(stat.S_IMODE(lib_script.stat().st_mode) & stat.S_IXUSR)
            self.assertEqual((unused_skill / "SKILL.md").read_text(encoding="utf-8"), "# untouched\n")

            res3 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res3.returncode, 0, res3.stderr)
            self.assertIn("(already current)", res3.stdout)
            self.assertEqual(res3.stderr, "")

    def test_export_writes_optional_agents_md_and_removes_when_deleted_or_emptied(self) -> None:
        password = "instructions-export-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            instr_file = data_dir / "workspaces" / "agent-a" / "AGENTS.md"
            instr_file.write_text("# Instructions A\nLine two", encoding="utf-8")

            out_dir = root / "repo-export"
            out_dir.mkdir()
            res1 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertIn("(updated)", res1.stdout)
            exported_md = out_dir / AGENTS_DIRNAME / "agent-a" / AGENT_INSTRUCTIONS_FILENAME
            self.assertEqual(exported_md.read_text(encoding="utf-8"), "# Instructions A\nLine two")
            self.assertFalse((out_dir / AGENTS_DIRNAME / "agent-b" / AGENT_INSTRUCTIONS_FILENAME).exists())

            instr_file.unlink()
            res2 = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("(updated)", res2.stdout)
            self.assertFalse(exported_md.exists())

    def test_zero_agent_export_and_legacy_upper_binding_regeneration(self) -> None:
        password = "zero-and-legacy-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zero_data = root / "zero-openbot-data"
            zero_data.mkdir()
            create_empty_v73_db(zero_data / OPENBOT_DB_FILENAME)
            (zero_data / VAULT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "record": _encrypt_host_secret(
                            '{"logins":[],"cards":[],"contacts":[],"apiKeys":[]}',
                            password,
                        ),
                    }
                ),
                encoding="utf-8",
            )

            zero_out = root / "zero-repo-export"
            zero_out.mkdir()
            res1 = self._run_cli(
                ["export", "--output", str(zero_out), "--openbot-dir", str(zero_data), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertIn("(updated)", res1.stdout)
            self.assertIn("cached_skills=0,", res1.stdout)
            zero_agents_dir = zero_out / AGENTS_DIRNAME
            self.assertTrue(zero_agents_dir.is_dir())
            self.assertEqual(list(zero_agents_dir.iterdir()), [])
            res2 = self._run_cli(
                ["export", "--output", str(zero_out), "--openbot-dir", str(zero_data), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("(already current)", res2.stdout)
            self.assertEqual(
                plan_openbot(config_dir=zero_out, openbot_data_dir=zero_data, vault_key=password).operations,
                (),
            )

            legacy_data = root / "legacy-openbot-data"
            legacy_data.mkdir()
            _seed_full_openbot_dir(legacy_data, lambda s: _encrypt_host_secret(s, password))
            legacy_out = root / "legacy-repo-export"
            legacy_out.mkdir()
            write_bindings(
                legacy_out,
                legacy_data,
                (
                    ResourceBinding("agent", "AGENT_A", "agent-a", "Agent A"),
                    ResourceBinding("agent", "AGENT_B", "agent-b", "Agent B"),
                ),
            )
            res_legacy = self._run_cli(
                ["export", "--output", str(legacy_out), "--openbot-dir", str(legacy_data), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_legacy.returncode, 0, res_legacy.stderr)
            self.assertEqual(
                sorted(p.name for p in (legacy_out / AGENTS_DIRNAME).iterdir() if not p.name.startswith(".")),
                ["agent-a", "agent-b"],
            )
            self.assertEqual(
                plan_openbot(config_dir=legacy_out, openbot_data_dir=legacy_data, vault_key=password).operations,
                (),
            )

    def test_e2e_export_linux_obk1_key_file_without_vault_key_arg(self) -> None:
        file_key = os.urandom(32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-linux-data"
            data_dir.mkdir()
            (data_dir / SECRET_STORAGE_KEY_FILENAME).write_text(
                base64.b64encode(file_key).decode("ascii") + "\n",
                encoding="utf-8",
            )
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_obk1_base64(s, file_key))

            out_dir = root / "repo-export"
            out_dir.mkdir()

            res = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir)],
                cwd=root,
                env_extra={"OPENBOT_VAULT_KEY": ""},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("(updated)", res.stdout)
            self._assert_expected_export(out_dir, data_dir)

    def test_failed_vault_decryption_leaves_existing_files_untouched(self) -> None:
        password = "correct-vault-password"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            out_dir = root / "repo-export"
            out_dir.mkdir()
            existing_vault = out_dir / "vault.json"
            existing_vault.write_text('{"sentinel": true}\n', encoding="utf-8")

            res = self._run_cli(
                [
                    "export",
                    "--output",
                    str(out_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    "wrong-vault-password",
                ],
                cwd=root,
            )
            self.assertEqual(res.returncode, 1)
            self.assertEqual(existing_vault.read_text(encoding="utf-8"), '{"sentinel": true}\n')
            self.assertFalse((out_dir / AGENTS_DIRNAME).exists())
            self.assertFalse(binding_path(out_dir).exists())

    def test_symlink_target_is_rejected(self) -> None:
        password = "sym-vault-password"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            out_dir = root / "repo-export"
            out_dir.mkdir()
            outside = root / "outside.json"
            outside.write_text("[]", encoding="utf-8")
            (out_dir / "channels.json").symlink_to(outside)

            res = self._run_cli(
                [
                    "export",
                    "--output",
                    str(out_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    password,
                ],
                cwd=root,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("not a regular file", res.stderr)

            (out_dir / "channels.json").unlink()
            outside_dir = root / "outside-dir"
            outside_dir.mkdir()
            (out_dir / AGENTS_DIRNAME).symlink_to(outside_dir)
            res_agents = self._run_cli(
                [
                    "export",
                    "--output",
                    str(out_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    password,
                ],
                cwd=root,
            )
            self.assertEqual(res_agents.returncode, 1)
            self.assertIn("not a regular directory", res_agents.stderr)

    def test_export_excludes_workflow_builder_and_cleans_legacy_export(self) -> None:
        password = "wb-export-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            wb_ws = data_dir / "workspaces" / WORKFLOW_BUILDER_AGENT_ID
            wb_ws.mkdir(parents=True)
            (wb_ws / AGENT_INSTRUCTIONS_FILENAME).write_text(
                "# Workflow builder\n\nBuilt-in instructions.\n",
                encoding="utf-8",
            )
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "INSERT INTO projection_agents VALUES (?, NULL, 'gpt-6-luna', NULL, 99, ?, 1)",
                (
                    WORKFLOW_BUILDER_AGENT_ID,
                    json.dumps(
                        {
                            "id": WORKFLOW_BUILDER_AGENT_ID,
                            "name": "Workflow builder",
                            "title": "Workflow builder",
                            "description": "",
                            "avatarSeed": WORKFLOW_BUILDER_AGENT_ID,
                            "avatarHue": None,
                            "avatarUrl": None,
                            "provider": "codex",
                            "model": "gpt-6-luna",
                            "reasoningEffort": "low",
                            "notifications": False,
                            "access": "full",
                            "computerUse": False,
                            "memory": False,
                            "threadId": None,
                            "workspacePath": str(wb_ws),
                            "preview": "No messages yet",
                            "updatedAt": None,
                        }
                    ),
                ),
            )
            conn.commit()
            conn.close()

            out_dir = root / "repo-export"
            legacy_wb_dir = out_dir / AGENTS_DIRNAME / "workflow-builder"
            legacy_wb_dir.mkdir(parents=True)
            (legacy_wb_dir / AGENT_METADATA_FILENAME).write_text(
                json.dumps({"name": "Workflow builder", "avatarSeed": WORKFLOW_BUILDER_AGENT_ID}) + "\n",
                encoding="utf-8",
            )
            write_bindings(
                out_dir,
                data_dir,
                (
                    ResourceBinding(
                        resource_type="agent",
                        key="workflow-builder",
                        remote_id=WORKFLOW_BUILDER_AGENT_ID,
                        last_known_name="Workflow builder",
                    ),
                ),
            )

            res = self._run_cli(
                [
                    "export",
                    "--output",
                    str(out_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    password,
                ],
                cwd=root,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            exported_dirs = sorted(p.name for p in (out_dir / AGENTS_DIRNAME).iterdir() if p.is_dir())
            self.assertEqual(exported_dirs, ["agent-a", "agent-b"])
            self.assertFalse(legacy_wb_dir.exists())
            bindings = load_bindings(out_dir, data_dir)
            self.assertNotIn(WORKFLOW_BUILDER_AGENT_ID, {b.remote_id for b in bindings})
            plan = plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan.operations, ())

    def test_export_excludes_one_time_and_inactive_routines(self) -> None:
        password = "once-export-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-paused', 'agent-a', 'Paused Weekly', 'Run weekly', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-paused', 'r-paused', '{\"kind\":\"weekly\",\"weekday\":1,\"time\":\"09:00\"}', '2026-12-07T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-paused-auto', 'agent-a', 'Local Completion Callback', 'Manual local completion event only', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-paused-auto', 'r-paused-auto', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-paused', 'r-paused-auto', 'agent-a', 'agent-b', 'paused handoff', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-paused-auto', 77.0, 66.0, '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-once-pending', 'agent-a', 'Once Pending', 'Remind', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-once-pending', 'r-once-pending', '{\"kind\":\"once\",\"date\":\"2026-12-20\",\"time\":\"09:00\"}', '2026-12-20T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-once-done', 'agent-a', 'Once Done', 'Done', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T09:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-once-done', 'r-once-done', '{\"kind\":\"once\",\"date\":\"2026-12-06\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T09:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-once', 'r-once-pending', 'agent-a', 'agent-b', 'once handoff', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-once-pending', 88.0, 99.0, '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-paused', 'ch-1', 'Channel Paused', 'Check weekly', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-paused', 'cr-paused', '{\"kind\":\"weekly\",\"weekday\":3,\"time\":\"11:00\"}', '2026-12-09T11:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-once-pending', 'ch-1', 'Channel Once Pending', 'Once', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-once-pending', 'cr-once-pending', '{\"kind\":\"once\",\"date\":\"2026-12-20\",\"time\":\"11:00\"}', '2026-12-20T11:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-once-done', 'ch-1', 'Channel Once Done', 'Done', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T11:00:00Z', 1, 'wait', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-once-done', 'cr-once-done', '{\"kind\":\"once\",\"date\":\"2026-12-06\",\"time\":\"11:00\"}', '2026-12-06T11:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T11:00:00Z', 1)"
            )
            conn.commit()
            conn.close()

            out_dir = root / "repo-export"
            res = self._run_cli(
                [
                    "export",
                    "--output",
                    str(out_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    password,
                ],
                cwd=root,
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            meta_a = json.loads((out_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(
                [(r["key"], r["active"]) for r in meta_a["routines"]],
                [("r-daily", True)],
            )
            self.assertNotIn("oneTimeRoutines", meta_a)

            channels = json.loads((out_dir / "channels.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [(r["key"], r["active"]) for r in channels[0]["routines"]],
                [("cr-1", True)],
            )
            self.assertNotIn("oneTimeRoutines", channels[0])

            settings = json.loads((out_dir / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual([f["routineKey"] for f in settings["routineFlows"]], ["r-daily"])
            position_node_keys = [p["nodeKey"] for p in settings.get("routineFlowPositions", [])]
            self.assertNotIn("routine:r-once-pending", position_node_keys)
            self.assertNotIn("routine:r-paused-auto", position_node_keys)

            plan = plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan.operations, ())

    def test_export_recovers_default_model_from_usage_limit_return(self) -> None:
        password = "export-failover-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            db_path = data_dir / OPENBOT_DB_FILENAME
            conn = sqlite3.connect(db_path)
            agent_a = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'").fetchone()[0]
            )
            restored_agent_a = {
                **agent_a,
                "provider": "pi",
                "model": "codex-pooler-hermes/gpt-6.3-astra",
                "reasoningEffort": "high",
                "fastMode": True,
                "ultrafast": True,
            }
            failed_agent_a = {
                **agent_a,
                "provider": "antigravity",
                "model": "gemini-helium",
                "reasoningEffort": "xhigh",
                "fastMode": False,
                "providerAccountId": "backup-acct",
                "usageLimitReturn": {
                    "provider": "pi",
                    "model": "codex-pooler-hermes/gpt-6.3-astra",
                    "reasoningEffort": "high",
                    "fastMode": True,
                    "ultrafast": True,
                    "cause": "provider-error",
                },
            }
            conn.execute(
                "UPDATE projection_agents SET model = ?, agent_json = ? WHERE agent_id = 'agent-a'",
                ("gemini-helium", json.dumps(failed_agent_a)),
            )
            conn.commit()
            conn.close()

            out_dir = root / "repo-export"
            first = export_openbot(output_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(first.changed)

            meta_path = out_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["provider"], "pi")
            self.assertEqual(meta["model"], "codex-pooler-hermes/gpt-6.3-astra")
            self.assertEqual(meta["reasoningEffort"], "high")
            self.assertIs(meta["preferences"]["fastMode"], True)
            self.assertIs(meta["preferences"]["ultrafast"], True)

            fmt_check = self._run_cli(["fmt", "--check", "--dir", str(out_dir)], cwd=root)
            self.assertEqual(fmt_check.returncode, 0, fmt_check.stderr)

            plan_failed = plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan_failed.operations, ())
            self.assertEqual(plan_failed.local_fingerprint, plan_failed.remote_fingerprint)

            conn = sqlite3.connect(db_path)
            conn.execute(
                "UPDATE projection_agents SET model = ?, agent_json = ? WHERE agent_id = 'agent-a'",
                ("codex-pooler-hermes/gpt-6.3-astra", json.dumps(restored_agent_a)),
            )
            conn.commit()
            conn.close()

            second = export_openbot(output_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertFalse(second.changed)

            plan_restored = plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan_restored.operations, ())
            self.assertEqual(plan_restored.local_fingerprint, plan_restored.remote_fingerprint)

    def test_export_agent_memory_source_excludes_backing_mcp_and_converges_with_fmt_and_plan(self) -> None:
        password = "export-memory-source-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            db_path = data_dir / OPENBOT_DB_FILENAME
            conn = sqlite3.connect(db_path)
            agent_a = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'").fetchone()[0]
            )
            agent_b = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-b'").fetchone()[0]
            )
            agent_a["memory"] = True
            agent_a["memorySource"] = {
                "app": "hindsight",
                "mcpServerId": "memory-hindsight-agent-a",
                "bankId": "agent-a-bank",
            }
            agent_b["memory"] = True
            agent_b["memorySource"] = {
                "app": "mem0",
                "mcpServerId": "memory-mem0-agent-b",
            }
            conn.execute(
                "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-a'",
                (json.dumps(agent_a),),
            )
            conn.execute(
                "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-b'",
                (json.dumps(agent_b),),
            )
            for pos, (sid, name, url, headers) in enumerate(
                (
                    (
                        "memory-hindsight-agent-a",
                        "Hindsight memory-agent-a",
                        "http://localhost:8888/mcp#account-memory-agent-a",
                        [{"key": "Authorization", "value": "Bearer hs-export-secret"}],
                    ),
                    (
                        "memory-mem0-agent-b",
                        "Mem0 memory-agent-b",
                        "https://mcp.mem0.ai/mcp/#account-memory-agent-b",
                        [],
                    ),
                    (
                        f"memory-hindsight-{WORKFLOW_BUILDER_AGENT_ID}",
                        f"Hindsight memory-{WORKFLOW_BUILDER_AGENT_ID}",
                        f"http://localhost:8888/mcp#account-memory-{WORKFLOW_BUILDER_AGENT_ID}",
                        [],
                    ),
                ),
                start=10,
            ):
                conn.execute(
                    """
                    INSERT INTO projection_mcp_servers (
                        mcp_server_id, name, transport, enabled, command, args_json,
                        env_json, env_passthrough_json, working_directory, url, headers_json,
                        position, created_at, updated_at
                    ) VALUES (?, ?, 'http', 1, '', '[]', '[]', '[]', '', ?, ?, ?, '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')
                    """,
                    (sid, name, url, json.dumps(headers), pos),
                )
            conn.commit()
            conn.close()

            (data_dir / MCP_ACCESS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "revision": 1,
                        "servers": {
                            "memory-hindsight-agent-a": {"agents": [], "everyone": "use", "roles": {}},
                            "memory-mem0-agent-b": {"agents": [], "everyone": "use", "roles": {}},
                            f"memory-hindsight-{WORKFLOW_BUILDER_AGENT_ID}": {
                                "agents": [],
                                "everyone": "use",
                                "roles": {},
                            },
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            out_dir = root / "repo-export"
            result = export_openbot(output_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(result.changed)

            meta_a = json.loads((out_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
            meta_b = json.loads((out_dir / AGENTS_DIRNAME / "agent-b" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(
                meta_a["preferences"]["memorySource"],
                {
                    "app": "hindsight",
                    "url": "http://localhost:8888/mcp",
                    "apiKey": "hs-export-secret",
                    "bankId": "agent-a-bank",
                },
            )
            self.assertEqual(meta_b["preferences"]["memorySource"], {"app": "mem0"})

            exported_mcp = json.loads((out_dir / "mcp.json").read_text(encoding="utf-8"))
            exported_mcp_names = [m["name"] for m in exported_mcp]
            self.assertNotIn("Hindsight memory-agent-a", exported_mcp_names)
            self.assertNotIn("Mem0 memory-agent-b", exported_mcp_names)
            self.assertNotIn(f"Hindsight memory-{WORKFLOW_BUILDER_AGENT_ID}", exported_mcp_names)
            self.assertTrue(len(exported_mcp) >= 1)

            bindings = load_bindings(out_dir, data_dir)
            mcp_binding_ids = {b.remote_id for b in bindings if b.resource_type == "mcp"}
            self.assertNotIn("memory-hindsight-agent-a", mcp_binding_ids)
            self.assertNotIn("memory-mem0-agent-b", mcp_binding_ids)

            fmt_check = self._run_cli(["fmt", "--check", "--dir", str(out_dir)], cwd=root)
            self.assertEqual(fmt_check.returncode, 0, fmt_check.stderr)

            plan = plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan.operations, ())
            self.assertEqual(plan.local_fingerprint, plan.remote_fingerprint)

    def test_export_reads_agent_skill_limit_preference_and_defaults(self) -> None:
        password = "skill-limit-export-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            out_dir = root / "repo-export"

            res_default = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_default.returncode, 0, res_default.stderr)
            server_default = json.loads((out_dir / "server.json").read_text(encoding="utf-8"))
            self.assertEqual(server_default["skillLimit"], {"limit": 128})
            keys = list(server_default.keys())
            self.assertEqual(keys.index("skillLimit"), keys.index("memoryLimit") + 1)

            skill_limit_file = data_dir / SERVER_PREFERENCE_FILES["skillLimit"]
            skill_limit_file.write_text(
                json.dumps({"version": 1, "limit": 256}),
                encoding="utf-8",
            )
            res_custom = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_custom.returncode, 0, res_custom.stderr)
            self.assertIn("(updated)", res_custom.stdout)
            server_custom = json.loads((out_dir / "server.json").read_text(encoding="utf-8"))
            self.assertEqual(server_custom["skillLimit"], {"limit": 256})

            res_repeat = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_repeat.returncode, 0, res_repeat.stderr)
            self.assertIn("(already current)", res_repeat.stdout)

            fmt_check = self._run_cli(["fmt", "--check", "--dir", str(out_dir)], cwd=root)
            self.assertEqual(fmt_check.returncode, 0, fmt_check.stderr)
            self.assertEqual(
                plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            skill_limit_file.write_text(
                json.dumps({"version": 1, "limit": 999}),
                encoding="utf-8",
            )
            res_invalid = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_invalid.returncode, 0, res_invalid.stderr)
            server_fallback = json.loads((out_dir / "server.json").read_text(encoding="utf-8"))
            self.assertEqual(server_fallback["skillLimit"], {"limit": 128})

    def test_export_channel_assignment_limit_defaults_and_non_defaults(self) -> None:
        password = "assignment-limit-export-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            out_dir = root / "repo-export"

            res_default = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_default.returncode, 0, res_default.stderr)
            channels_default = json.loads((out_dir / "channels.json").read_text(encoding="utf-8"))
            self.assertNotIn("assignmentLimit", channels_default[0])

            def _set_channel_limits(parallel: object, assignment: object) -> None:
                conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
                ch_db = json.loads(
                    conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
                )
                if parallel is None:
                    ch_db.pop("parallelLimit", None)
                else:
                    ch_db["parallelLimit"] = parallel
                if assignment is None:
                    ch_db.pop("assignmentLimit", None)
                else:
                    ch_db["assignmentLimit"] = assignment
                conn.execute(
                    "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                    (json.dumps(ch_db),),
                )
                conn.commit()
                conn.close()

            _set_channel_limits(4, 24)
            res_custom = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_custom.returncode, 0, res_custom.stderr)
            self.assertIn("(updated)", res_custom.stdout)
            channels_custom = json.loads((out_dir / "channels.json").read_text(encoding="utf-8"))
            self.assertEqual(channels_custom[0]["parallelLimit"], 4)
            self.assertEqual(channels_custom[0]["assignmentLimit"], 24)
            ch_keys = list(channels_custom[0].keys())
            self.assertEqual(ch_keys.index("assignmentLimit"), ch_keys.index("parallelLimit") + 1)
            self.assertEqual(ch_keys.index("image"), ch_keys.index("assignmentLimit") + 1)

            res_repeat = self._run_cli(
                ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res_repeat.returncode, 0, res_repeat.stderr)
            self.assertIn("(already current)", res_repeat.stdout)

            fmt_check = self._run_cli(["fmt", "--check", "--dir", str(out_dir)], cwd=root)
            self.assertEqual(fmt_check.returncode, 0, fmt_check.stderr)
            self.assertEqual(
                plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            for omit_val in (8, 65, True):
                _set_channel_limits(None, omit_val)
                res_omit = self._run_cli(
                    ["export", "--output", str(out_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                    cwd=root,
                )
                self.assertEqual(res_omit.returncode, 0, res_omit.stderr)
                channels_omit = json.loads((out_dir / "channels.json").read_text(encoding="utf-8"))
                self.assertNotIn("assignmentLimit", channels_omit[0])

    def test_export_agent_and_channel_webhook_routines_with_cache_bindings(self) -> None:
        password = "webhook-export-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-wh-uuid-1', 'agent-a', 'PR Opened', 'Review opened PR', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'thread')"
            )
            conn.execute(
                "INSERT INTO projection_routine_webhooks VALUES ('r-wh-uuid-1', 'route-agent-1', 'pull_request', ?, 'c2VjcmV0', 'https://relay.example/wh/route-agent-1', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                (json.dumps([{"pointer": "/action", "value": "opened"}]),),
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-wh-paused', 'agent-a', 'Paused Hook', 'Ignore', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_webhooks VALUES ('r-wh-paused', 'route-agent-paused', NULL, '[]', 'c2VjcmV0', NULL, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-wh-1', 'r-wh-uuid-1', 'agent-a', 'agent-b', 'webhook handoff', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-wh-uuid-1', 150.0, 250.0, '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-wh-uuid-1', 'ch-1', 'Deploy Hook', 'Notify deploy', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'skip', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_webhooks VALUES ('cr-wh-uuid-1', 'route-ch-1', NULL, '[]', 'c2VjcmV0', 'https://relay.example/wh/route-ch-1', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.commit()
            conn.close()

            out_dir = root / "repo-export"
            result = export_openbot(output_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(result.changed)

            meta_a = json.loads((out_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
            routines_a = {r["key"]: r for r in meta_a["routines"]}
            self.assertEqual(sorted(routines_a), ["r-daily", "r-wh-uuid-1"])
            self.assertEqual(
                routines_a["r-wh-uuid-1"]["webhook"],
                {"eventType": "pull_request", "filters": [{"pointer": "/action", "value": "opened"}]},
            )
            self.assertNotIn("schedule", routines_a["r-wh-uuid-1"])
            self.assertNotIn("route-agent-1", json.dumps(meta_a))
            self.assertNotIn("relay.example", json.dumps(meta_a))
            self.assertNotIn("c2VjcmV0", json.dumps(meta_a))

            channels = json.loads((out_dir / "channels.json").read_text(encoding="utf-8"))
            routines_ch = {r["key"]: r for r in channels[0]["routines"]}
            self.assertEqual(sorted(routines_ch), ["cr-1", "cr-wh-uuid-1"])
            self.assertEqual(
                routines_ch["cr-wh-uuid-1"]["webhook"],
                {"eventType": None, "filters": []},
            )

            cache = load_binding_cache(out_dir, data_dir)
            self.assertEqual(
                cache.webhook_routines,
                (
                    WebhookRoutineBinding("agent", "r-wh-uuid-1", "agent-a", "r-wh-uuid-1", "route-agent-1", "PR Opened"),
                    WebhookRoutineBinding("channel", "cr-wh-uuid-1", "ch-1", "cr-wh-uuid-1", "route-ch-1", "Deploy Hook"),
                ),
            )

            fmt_check = self._run_cli(["fmt", "--check", "--dir", str(out_dir)], cwd=root)
            self.assertEqual(fmt_check.returncode, 0, fmt_check.stderr)
            self.assertEqual(
                plan_openbot(config_dir=out_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            write_bindings(
                out_dir,
                data_dir,
                cache.bindings,
                managed_skills=cache.managed_skills,
                webhook_routines=(
                    WebhookRoutineBinding("agent", "pr-opened", "agent-a", "r-wh-uuid-1", "route-agent-1", "PR Opened"),
                    WebhookRoutineBinding("channel", "deploy-hook", "ch-1", "cr-wh-uuid-1", "route-ch-1", "Deploy Hook"),
                ),
            )
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("UPDATE projection_agent_routines SET name = 'PR Opened v2' WHERE routine_id = 'r-wh-uuid-1'")
            conn.execute("UPDATE projection_routine_webhooks SET route_id = 'route-agent-replaced' WHERE routine_id = 'r-wh-uuid-1'")
            conn.commit()
            conn.close()

            reexport = export_openbot(output_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(reexport.changed)
            meta_a_after = json.loads((out_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
            self.assertIn("pr-opened", [r["key"] for r in meta_a_after["routines"]])
            settings_after = json.loads((out_dir / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("pr-opened", [f["routineKey"] for f in settings_after["routineFlows"]])
            self.assertIn("routine:pr-opened", [p["nodeKey"] for p in settings_after["routineFlowPositions"]])
            cache_after = load_binding_cache(out_dir, data_dir)
            self.assertEqual(
                cache_after.webhook_routines,
                (
                    WebhookRoutineBinding("agent", "pr-opened", "agent-a", "r-wh-uuid-1", "route-agent-replaced", "PR Opened v2"),
                    WebhookRoutineBinding("channel", "deploy-hook", "ch-1", "cr-wh-uuid-1", "route-ch-1", "Deploy Hook"),
                ),
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("UPDATE projection_routine_webhooks SET route_id = 'route-agent-3', url = 'https://relay.example/wh/route-agent-3' WHERE routine_id = 'r-wh-uuid-1'")
            conn.commit()
            conn.close()
            route_only_export = export_openbot(output_dir=out_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertFalse(route_only_export.changed)
            self.assertEqual(
                load_binding_cache(out_dir, data_dir).webhook_routines[0].route_id,
                "route-agent-3",
            )
