from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openbot_setup.bindings import binding_path
from openbot_setup.constants import (
    AGENT_SKILL_LIMITS,
    DEFAULT_AGENT_SKILL_LIMIT,
    DEFAULT_CONTEXT_COMPACTION_SIZE,
    MCP_ACCESS_FILENAME,
    OPENBOT_DB_FILENAME,
    SERVER_PREFERENCE_FILES,
    SIDEBAR_LAYOUT_FILENAME,
    SIDEBAR_PIN_LIMIT,
    SIDEBAR_PINS_FILENAME,
    VAULT_FILENAME,
    WORKFLOW_BUILDER_AGENT_ID,
)
from openbot_setup.errors import PlanError
from openbot_setup.instructions import read_workspace_instructions
from openbot_setup.local_state import load_desired_state
from openbot_setup.planning import plan_openbot
from openbot_setup.rendering import render_plan
from openbot_setup.safe_storage import SafeStorageResolver
from test_export import CLI_BIN, PROJECT_ROOT, _encrypt_host_secret, _seed_full_openbot_dir


class PlanTests(unittest.TestCase):
    def _run_cli(
        self,
        args: list[str],
        cwd: Path,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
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

    def test_export_then_plan_shows_no_changes_and_remains_readonly(self) -> None:
        password = "plan-readonly-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            bpath = binding_path(cfg_dir)
            bindings_before = bpath.read_bytes()
            db_before = (data_dir / OPENBOT_DB_FILENAME).read_bytes()

            res1 = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertEqual(res1.stdout, "No changes.\n")
            self.assertEqual(bpath.read_bytes(), bindings_before)
            self.assertEqual((data_dir / OPENBOT_DB_FILENAME).read_bytes(), db_before)

            bpath.unlink()
            res2 = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertEqual(res2.stdout, "No changes.\n")
            self.assertFalse(bpath.exists())

            with patch(
                "openbot_setup.snapshot.read_workspace_instructions",
                wraps=read_workspace_instructions,
            ) as instr_mock:
                no_op_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(no_op_plan.operations, ())
            self.assertEqual(instr_mock.call_count, 2)

    def test_bound_rename_plans_in_place_update(self) -> None:
        password = "plan-rename-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            meta_a = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_a.read_text(encoding="utf-8"))
            agent_a["name"] = "Renamed Agent"
            meta_a.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

            plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(len(plan.operations), 1)
            op = plan.operations[0]
            self.assertEqual(op.action, "update")
            self.assertEqual(op.resource_type, "agent")
            self.assertEqual(op.key, "agent-a")
            self.assertEqual(op.remote_id, "agent-a")
            self.assertEqual([c.field for c in op.changes], ["name"])

            cli_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
            self.assertIn("Plan: 0 to add, 1 to change, 0 to destroy.", cli_res.stdout)

    def test_stale_binding_recreates_or_readopts_and_ambiguous_name_fails(self) -> None:
        password = "plan-error-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("DELETE FROM projection_agents WHERE agent_id = 'agent-b'")
            conn.commit()
            conn.close()

            recreate_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            recreate_ops = [op for op in recreate_plan.operations if op.resource_type == "agent"]
            self.assertEqual([(op.action, op.key, op.remote_id) for op in recreate_ops], [("create", "agent-b", None)])

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "INSERT INTO projection_agents VALUES ('agent-b-new', NULL, 'm', '2026-12-05T00:00:00Z', 2, ?, 1)",
                (
                    json.dumps(
                        {
                            "id": "agent-b-new",
                            "name": "Agent B",
                            "title": "Title B",
                            "description": "Desc B",
                            "avatarSeed": "seed-b",
                            "avatarHue": 60,
                            "provider": "claude",
                            "model": "claude-sonnet-4-6",
                            "reasoningEffort": "medium",
                            "notifications": True,
                            "access": "full",
                            "computerUse": False,
                            "threadId": None,
                            "workspacePath": str(data_dir / "workspaces" / "agent-b-new"),
                            "preview": "No messages yet",
                            "updatedAt": "2026-12-05T00:00:00Z",
                            "avatarUrl": None,
                            "backupModels": {"automatic": True, "order": []},
                        }
                    ),
                ),
            )
            conn.commit()
            conn.close()

            readopt_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(dict(readopt_plan.agent_ids)["agent-b"], "agent-b-new")
            self.assertFalse(any(op.resource_type == "agent" and op.key == "agent-b" and op.action == "create" for op in readopt_plan.operations))

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("DELETE FROM projection_agents WHERE agent_id = 'agent-b-new'")
            conn.commit()
            conn.close()

            meta_a = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_b = cfg_dir / "agents" / "agent-b" / "metadata.json"
            original_a = meta_a.read_text(encoding="utf-8")
            original_b = meta_b.read_text(encoding="utf-8")
            renamed_a = json.loads(original_a)
            renamed_a["name"] = "Agent A Renamed"
            renamed_b = json.loads(original_b)
            renamed_b["name"] = "Agent A"
            meta_a.write_text(json.dumps(renamed_a, indent=2) + "\n", encoding="utf-8")
            meta_b.write_text(json.dumps(renamed_b, indent=2) + "\n", encoding="utf-8")

            precedence_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(dict(precedence_plan.agent_ids).get("agent-a"), "agent-a")
            self.assertNotIn("agent-b", dict(precedence_plan.agent_ids))
            self.assertEqual(
                [(op.action, op.key, op.remote_id) for op in precedence_plan.operations if op.resource_type == "agent"],
                [("create", "agent-b", None), ("update", "agent-a", "agent-a")],
            )

            meta_a.write_text(original_a, encoding="utf-8")
            meta_b.write_text(original_b, encoding="utf-8")
            binding_path(cfg_dir).unlink()
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "INSERT INTO projection_agents VALUES ('agent-dup', NULL, 'm', '2026-12-05T00:00:00Z', 2, ?, 1)",
                (json.dumps({"id": "agent-dup", "name": "Agent A"}),),
            )
            conn.commit()
            conn.close()

            with self.assertRaises(PlanError) as dup_ctx:
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertIn("matches multiple", str(dup_ctx.exception))

    def test_secrets_are_redacted_and_no_color_flags_work(self) -> None:
        password = "plan-secret-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )

            secret_token = "ultra-secret-vault-value-99999"
            secret_provider_key = "ultra-secret-provider-key-88888"
            secret_mcp_env = "ultra-secret-mcp-env-77777"

            vault = json.loads((cfg_dir / "vault.json").read_text(encoding="utf-8"))
            vault["api_keys"]["NEW_SECRET"] = secret_token
            (cfg_dir / "vault.json").write_text(json.dumps(vault, indent=2) + "\n", encoding="utf-8")

            settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
            settings["customProviders"][0]["apiKey"] = secret_provider_key
            (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

            mcp = json.loads((cfg_dir / "mcp.json").read_text(encoding="utf-8"))
            mcp[0]["env"] = [{"key": "TOKEN", "value": secret_mcp_env}]
            (cfg_dir / "mcp.json").write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")

            for flag in ("--no-color", "-no-color"):
                res = self._run_cli(
                    ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password, flag],
                    cwd=root,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertNotIn(secret_token, res.stdout)
                self.assertNotIn(secret_provider_key, res.stdout)
                self.assertNotIn(secret_mcp_env, res.stdout)
                self.assertIn("sha256:", res.stdout)
                self.assertNotIn("\033[", res.stdout)

            res_env = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
                env_extra={"NO_COLOR": "1"},
            )
            self.assertEqual(res_env.returncode, 0, res_env.stderr)
            self.assertNotIn("\033[", res_env.stdout)

    def test_mcp_access_validation_defaults_rendering_and_example(self) -> None:
        example_desired = load_desired_state(PROJECT_ROOT / "example")
        self.assertEqual(
            [(m["name"], m.get("allowAllAgents")) for m in example_desired.mcp],
            [("codebase-memory-mcp", False), ("cua-driver", False)],
        )
        example_agents = {a["key"]: a["mcpServers"] for a in example_desired.agents}
        self.assertEqual(
            example_agents,
            {
                "backend-engineer": ["codebase-memory-mcp"],
                "code-reviewer": [],
                "release-manager": [],
            },
        )

        password = "plan-mcp-validation-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            mcp_path = cfg_dir / "mcp.json"
            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            original_mcp = mcp_path.read_text(encoding="utf-8")
            original_meta_a = meta_a_path.read_text(encoding="utf-8")

            mcp_omitted = json.loads(original_mcp)
            mcp_omitted[0].pop("allowAllAgents", None)
            mcp_path.write_text(json.dumps(mcp_omitted, indent=2) + "\n", encoding="utf-8")
            meta_omitted = json.loads(original_meta_a)
            meta_omitted.pop("mcpServers", None)
            meta_a_path.write_text(json.dumps(meta_omitted, indent=2) + "\n", encoding="utf-8")

            plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                [(op.resource_type, op.key) for op in plan.operations],
                [("mcp", "custom-mcp")],
            )
            self.assertIn("~ allowAllAgents: true -> false", render_plan(plan))

            meta_assigned = json.loads(original_meta_a)
            meta_assigned["mcpServers"] = ["custom-mcp"]
            meta_a_path.write_text(json.dumps(meta_assigned, indent=2) + "\n", encoding="utf-8")
            rendered = render_plan(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            )
            self.assertIn('+ mcpServers: "custom-mcp"', rendered)
            self.assertNotIn("sha256:", rendered)

            with self.assertRaises(PlanError):
                mcp_true = json.loads(original_mcp)
                mcp_true[0]["allowAllAgents"] = True
                mcp_path.write_text(json.dumps(mcp_true, indent=2) + "\n", encoding="utf-8")
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            mcp_path.write_text(original_mcp, encoding="utf-8")
            for bad_mcps in (
                ["missing-mcp"],
                ["custom-mcp", "custom-mcp"],
                ["e\u0301"],
                "custom-mcp",
                [""],
            ):
                bad_meta = json.loads(original_meta_a)
                bad_meta["mcpServers"] = bad_mcps
                meta_a_path.write_text(json.dumps(bad_meta, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError):
                    load_desired_state(cfg_dir)

            meta_a_path.write_text(original_meta_a, encoding="utf-8")
            for bad_flag in ("true", 1, None):
                bad_mcp = json.loads(original_mcp)
                bad_mcp[0]["allowAllAgents"] = bad_flag
                mcp_path.write_text(json.dumps(bad_mcp, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError):
                    load_desired_state(cfg_dir)

    def test_plan_detects_unscoped_vault_api_keys(self) -> None:
        password = "plan-unscoped-vault-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            storage = SafeStorageResolver(password, data_dir=data_dir)
            vault_payload = {
                "logins": [{"id": "l1", "website": "https://example.com", "username": "u", "password": "secret"}],
                "cards": [],
                "contacts": [],
                "apiKeys": [
                    {"id": "k1", "name": "SHARED_API_KEY", "key": "shared-secret-value", "notes": ""},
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
                        "record": storage.encrypt_base64(json.dumps(vault_payload), VAULT_FILENAME),
                    }
                ),
                encoding="utf-8",
            )

            plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertNotEqual(plan.local_fingerprint, plan.remote_fingerprint)
            self.assertEqual(len(plan.operations), 1)
            op = plan.operations[0]
            self.assertEqual(op.resource_type, "vault")
            self.assertEqual(op.action, "update")
            self.assertEqual(len(op.changes), 1)
            self.assertEqual(op.changes[0].field, "unscopedApiKeys")
            self.assertEqual(op.changes[0].before, ["SHARED_API_KEY"])
            self.assertEqual(op.changes[0].after, [])
            rendered = render_plan(plan)
            self.assertIn('~ unscopedApiKeys: ["SHARED_API_KEY"] -> []', rendered)

    def test_sidebar_sections_validation_order_independence_repair_and_rendering(self) -> None:
        example_desired = load_desired_state(PROJECT_ROOT / "example")
        self.assertEqual(
            example_desired.settings["sidebarSections"],
            [
                {
                    "name": "Channels",
                    "parent": "Engineering",
                    "agentKeys": [],
                    "channelKeys": ["code-review", "engineering"],
                },
                {
                    "name": "Engineering",
                    "agentKeys": ["backend-engineer", "code-reviewer"],
                    "channelKeys": [],
                },
            ],
        )

        password = "plan-sidebar-sections-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            settings_path = cfg_dir / "settings.json"
            original_settings_text = settings_path.read_text(encoding="utf-8")
            layout_path = data_dir / SIDEBAR_LAYOUT_FILENAME
            original_layout_text = layout_path.read_text(encoding="utf-8")

            no_chan_settings = json.loads(original_settings_text)
            no_chan_settings["sidebarSections"] = [
                {"name": "Core", "parent": None, "agentKeys": ["agent-a"]},
            ]
            settings_path.write_text(json.dumps(no_chan_settings, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            sec_core = "11111111-1111-4111-8111-111111111111"
            sec_child = "22222222-2222-4222-8222-222222222222"
            layout_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "revision": 4,
                        "sections": [
                            {"id": sec_core, "name": "Core"},
                            {"id": sec_child, "name": "Rooms", "parentId": sec_core},
                        ],
                        "order": ["unassigned", sec_core, sec_child, "people"],
                        "agentAssignments": {"agent-a": sec_core, "ch-1": sec_child},
                        "agentOrder": ["ch-1", "agent-a"],
                    }
                ),
                encoding="utf-8",
            )
            shuffled_settings = json.loads(original_settings_text)
            shuffled_settings["sidebarSections"] = [
                {"name": "Core", "agentKeys": ["agent-a"], "channelKeys": []},
                {"name": "Rooms", "parent": "Core", "agentKeys": [], "channelKeys": ["ch-1"]},
            ]
            settings_path.write_text(json.dumps(shuffled_settings, indent=2) + "\n", encoding="utf-8")
            shuffled_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(shuffled_plan.operations, ())
            self.assertEqual(shuffled_plan.local_fingerprint, shuffled_plan.remote_fingerprint)

            diff_settings = json.loads(original_settings_text)
            diff_settings["sidebarSections"] = [
                {"name": "Beta", "parent": "Core", "agentKeys": ["agent-b"], "channelKeys": []},
                {"name": "Core", "agentKeys": [], "channelKeys": ["ch-1"]},
            ]
            settings_path.write_text(json.dumps(diff_settings, indent=2) + "\n", encoding="utf-8")
            diff_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            diff_rendered = render_plan(diff_plan)
            self.assertIn('+ sidebarSections."Beta":', diff_rendered)
            self.assertIn('- sidebarSections."Rooms":', diff_rendered)
            self.assertIn('~ sidebarSections."Core".agentKeys: ["agent-a"] -> []', diff_rendered)
            self.assertIn('~ sidebarSections."Core".channelKeys: [] -> ["ch-1"]', diff_rendered)
            self.assertNotIn("sha256:", diff_rendered)

            settings_path.write_text(original_settings_text, encoding="utf-8")
            layout_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "revision": 1,
                        "sections": [{"id": "section-legacy", "name": "Core"}],
                        "order": ["section-legacy"],
                        "agentAssignments": {"agent-a": "section-legacy"},
                        "agentOrder": ["agent-a"],
                    }
                ),
                encoding="utf-8",
            )
            repair_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertNotEqual(repair_plan.local_fingerprint, repair_plan.remote_fingerprint)
            self.assertEqual(
                [(op.resource_type, op.key) for op in repair_plan.operations],
                [("settings", "settings")],
            )
            repair_rendered = render_plan(repair_plan)
            self.assertIn('~ sidebarLayout: "invalid (order,section_ids)" -> "valid"', repair_rendered)

            layout_path.write_text(original_layout_text, encoding="utf-8")
            invalid_sections_cases = [
                [{"name": "Bad", "agentKeys": [], "channelKeys": ["missing-ch"]}],
                [{"name": "Bad", "agentKeys": ["agent-a", "agent-a"]}],
                [{"name": "A", "agentKeys": ["agent-a"]}, {"name": "B", "agentKeys": ["agent-a"]}],
                [{"name": "Bad", "channelKeys": ["ch-1", "ch-1"]}],
                [{"name": "A", "channelKeys": ["ch-1"]}, {"name": "B", "channelKeys": ["ch-1"]}],
                [{"name": "Child", "parent": "Missing"}],
                [{"name": "Self", "parent": "Self"}],
                [{"name": "A", "parent": "B"}, {"name": "B", "parent": "A"}],
                [
                    {"name": "L0"},
                    {"name": "L1", "parent": "L0"},
                    {"name": "L2", "parent": "L1"},
                    {"name": "L3", "parent": "L2"},
                ],
                [{"name": " LeadingSpace"}],
                [{"name": "x" * 41}],
                [{"name": "Core"}, {"name": "core"}],
                [{"name": f"Sec-{i}"} for i in range(101)],
            ]
            for bad_sections in invalid_sections_cases:
                bad_settings = json.loads(original_settings_text)
                bad_settings["sidebarSections"] = bad_sections
                settings_path.write_text(json.dumps(bad_settings, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=f"failed to reject {bad_sections!r}"):
                    load_desired_state(cfg_dir)

    def test_channel_pins_validation_order_independence_and_rendering(self) -> None:
        example_desired = load_desired_state(PROJECT_ROOT / "example")
        example_channels = {str(c["key"]): c for c in example_desired.channels}
        self.assertTrue(example_channels["code-review"].get("pinned"))
        self.assertNotIn("pinned", example_channels["engineering"])

        password = "plan-channel-pins-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            channels_path = cfg_dir / "channels.json"
            pins_path = data_dir / SIDEBAR_PINS_FILENAME
            original_channels = json.loads(channels_path.read_text(encoding="utf-8"))
            self.assertTrue(original_channels[0]["pinned"])

            pins_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "members": {
                            "owner": {
                                "items": [
                                    {"kind": "channel", "id": "ch-1"},
                                    {"kind": "agent", "id": "agent-a"},
                                ],
                                "updatedAt": "2026-12-06T00:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            reordered_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(reordered_plan.operations, ())
            self.assertEqual(reordered_plan.local_fingerprint, reordered_plan.remote_fingerprint)

            unpinned_false = json.loads(json.dumps(original_channels))
            unpinned_false[0]["pinned"] = False
            channels_path.write_text(json.dumps(unpinned_false, indent=2) + "\n", encoding="utf-8")
            unpin_false_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                [(op.resource_type, op.key, op.action) for op in unpin_false_plan.operations],
                [("channel", "ch-1", "update")],
            )
            self.assertIn("~ pinned: true -> null", render_plan(unpin_false_plan))

            unpinned_omitted = json.loads(json.dumps(original_channels))
            unpinned_omitted[0].pop("pinned", None)
            channels_path.write_text(json.dumps(unpinned_omitted, indent=2) + "\n", encoding="utf-8")
            unpin_omitted_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(unpin_false_plan.local_fingerprint, unpin_omitted_plan.local_fingerprint)
            self.assertEqual(
                [(op.action, op.resource_type, op.key, op.changes) for op in unpin_false_plan.operations],
                [(op.action, op.resource_type, op.key, op.changes) for op in unpin_omitted_plan.operations],
            )
            self.assertEqual(render_plan(unpin_false_plan), render_plan(unpin_omitted_plan))

            pins_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "members": {
                            "owner": {
                                "items": [{"kind": "agent", "id": "agent-a"}],
                                "updatedAt": "2026-12-06T00:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            channels_path.write_text(json.dumps(unpinned_false, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            channels_path.write_text(json.dumps(original_channels, indent=2) + "\n", encoding="utf-8")
            pin_add_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                [(op.resource_type, op.key, op.action) for op in pin_add_plan.operations],
                [("channel", "ch-1", "update")],
            )
            self.assertIn("~ pinned: null -> true", render_plan(pin_add_plan))

            with_new_channel = json.loads(json.dumps(original_channels))
            with_new_channel.append(
                {
                    "key": "ch-new",
                    "name": "new-room",
                    "title": "",
                    "instructions": "",
                    "members": ["agent-a"],
                    "lead": "agent-a",
                    "image": None,
                    "archived": False,
                    "pinned": True,
                    "routines": [],
                }
            )
            channels_path.write_text(json.dumps(with_new_channel, indent=2) + "\n", encoding="utf-8")
            create_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            create_rendered = render_plan(create_plan)
            self.assertIn('+ channel "ch-new"', create_rendered)
            self.assertIn("+ pinned: true", create_rendered)

            for bad_val in ("true", 1, None):
                bad_channels = json.loads(json.dumps(original_channels))
                bad_channels[0]["pinned"] = bad_val
                channels_path.write_text(json.dumps(bad_channels, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError):
                    load_desired_state(cfg_dir)

            channels_path.write_text(json.dumps(original_channels, indent=2) + "\n", encoding="utf-8")
            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            original_meta_a = meta_a_path.read_text(encoding="utf-8")
            for bad_val in ("true", 1, None):
                bad_meta = json.loads(original_meta_a)
                bad_meta["preferences"]["pinned"] = bad_val
                meta_a_path.write_text(json.dumps(bad_meta, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError):
                    load_desired_state(cfg_dir)
            meta_a_path.write_text(original_meta_a, encoding="utf-8")

            too_many_channels = [
                {
                    "key": f"ch-{i:04d}",
                    "name": f"room-{i:04d}",
                    "title": "",
                    "instructions": "",
                    "members": ["agent-a"],
                    "lead": "agent-a",
                    "image": None,
                    "archived": False,
                    "pinned": True,
                    "routines": [],
                }
                for i in range(SIDEBAR_PIN_LIMIT)
            ]
            channels_path.write_text(json.dumps(too_many_channels), encoding="utf-8")
            with self.assertRaises(PlanError) as ctx:
                load_desired_state(cfg_dir)
            self.assertIn(str(SIDEBAR_PIN_LIMIT), str(ctx.exception))

    def test_context_compaction_sizes_validation_legacy_migration_and_rendering(self) -> None:
        example_desired = load_desired_state(PROJECT_ROOT / "example")
        self.assertNotIn("claudeCompactWindow", example_desired.server)
        self.assertEqual(
            example_desired.server["contextCompactionSizes"],
            [{"provider": "pi", "tokens": 600_000}],
        )

        password = "plan-compaction-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            server_path = cfg_dir / "server.json"
            base_server = json.loads(server_path.read_text(encoding="utf-8"))

            unsorted_with_default = json.loads(json.dumps(base_server))
            unsorted_with_default["contextCompactionSizes"] = [
                {"provider": "pi", "tokens": 600_000},
                {"provider": "codex", "tokens": DEFAULT_CONTEXT_COMPACTION_SIZE},
                {"provider": "claude", "tokens": None},
            ]
            server_path.write_text(json.dumps(unsorted_with_default, indent=2) + "\n", encoding="utf-8")
            desired_sorted = load_desired_state(cfg_dir)
            self.assertEqual(
                desired_sorted.server["contextCompactionSizes"],
                [
                    {"provider": "claude", "tokens": None},
                    {"provider": "pi", "tokens": 600_000},
                ],
            )

            legacy_only = {k: v for k, v in base_server.items() if k != "contextCompactionSizes"}
            legacy_only["claudeCompactWindow"] = None
            server_path.write_text(json.dumps(legacy_only, indent=2) + "\n", encoding="utf-8")
            desired_legacy_only = load_desired_state(cfg_dir)
            self.assertNotIn("claudeCompactWindow", desired_legacy_only.server)
            self.assertEqual(
                desired_legacy_only.server["contextCompactionSizes"],
                [{"provider": "claude", "tokens": None}],
            )

            legacy_default = {k: v for k, v in base_server.items() if k != "contextCompactionSizes"}
            legacy_default["claudeCompactWindow"] = DEFAULT_CONTEXT_COMPACTION_SIZE
            server_path.write_text(json.dumps(legacy_default, indent=2) + "\n", encoding="utf-8")
            desired_legacy_default = load_desired_state(cfg_dir)
            self.assertEqual(desired_legacy_default.server["contextCompactionSizes"], [])

            legacy_before = {
                "claudeCompactWindow": 400_000,
                **{k: v for k, v in base_server.items() if k != "contextCompactionSizes"},
                "contextCompactionSizes": [{"provider": "pi", "tokens": 600_000}],
            }
            server_path.write_text(json.dumps(legacy_before, indent=2) + "\n", encoding="utf-8")
            desired_legacy_before = load_desired_state(cfg_dir)

            legacy_after = {
                **{k: v for k, v in base_server.items() if k != "contextCompactionSizes"},
                "contextCompactionSizes": [{"provider": "pi", "tokens": 600_000}],
                "claudeCompactWindow": 400_000,
            }
            server_path.write_text(json.dumps(legacy_after, indent=2) + "\n", encoding="utf-8")
            desired_legacy_after = load_desired_state(cfg_dir)

            self.assertEqual(desired_legacy_before.fingerprint, desired_legacy_after.fingerprint)
            self.assertNotIn("claudeCompactWindow", desired_legacy_after.server)
            self.assertEqual(
                desired_legacy_after.server["contextCompactionSizes"],
                [
                    {"provider": "claude", "tokens": 400_000},
                    {"provider": "pi", "tokens": 600_000},
                ],
            )

            for conflict_legacy, conflict_sizes in (
                (400_000, [{"provider": "claude", "tokens": 600_000}]),
                (None, [{"provider": "claude", "tokens": None}]),
                (None, [{"provider": "claude", "tokens": DEFAULT_CONTEXT_COMPACTION_SIZE}]),
            ):
                for ordered_payload in (
                    {"claudeCompactWindow": conflict_legacy, **base_server, "contextCompactionSizes": conflict_sizes},
                    {**base_server, "contextCompactionSizes": conflict_sizes, "claudeCompactWindow": conflict_legacy},
                ):
                    server_path.write_text(json.dumps(ordered_payload, indent=2) + "\n", encoding="utf-8")
                    with self.assertRaises(PlanError):
                        load_desired_state(cfg_dir)

            invalid_list_cases: list[object] = [
                {},
                "pi",
                None,
                123,
                ["pi"],
                [{"provider": "pi"}],
                [{"provider": "pi", "token": 600_000}],
                [{"provider": "pi", "tokens": 600_000, "extra": 1}],
                [{"provider": 123, "tokens": 600_000}],
                [{"provider": "bogus", "tokens": 200_000}],
                [{"provider": "pi", "tokens": 600_000}, {"provider": "pi", "tokens": 800_000}],
                [
                    {"provider": "pi", "tokens": DEFAULT_CONTEXT_COMPACTION_SIZE},
                    {"provider": "pi", "tokens": 600_000},
                ],
            ]
            for bad_sizes_val in invalid_list_cases:
                bad_server = json.loads(json.dumps(base_server))
                bad_server["contextCompactionSizes"] = bad_sizes_val
                server_path.write_text(json.dumps(bad_server, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=f"failed to reject {bad_sizes_val!r}"):
                    load_desired_state(cfg_dir)

            for bad_tokens in (99_999, 1_000_001, True, False, 200_000.0, "200000"):
                bad_size_server = json.loads(json.dumps(base_server))
                bad_size_server["contextCompactionSizes"] = [{"provider": "pi", "tokens": bad_tokens}]
                server_path.write_text(json.dumps(bad_size_server, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=f"failed to reject token {bad_tokens!r}"):
                    load_desired_state(cfg_dir)

                bad_legacy_server = {k: v for k, v in base_server.items() if k != "contextCompactionSizes"}
                bad_legacy_server["claudeCompactWindow"] = bad_tokens
                server_path.write_text(json.dumps(bad_legacy_server, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=f"failed to reject legacy token {bad_tokens!r}"):
                    load_desired_state(cfg_dir)

            (data_dir / SERVER_PREFERENCE_FILES["claudeCompactWindow"]).write_text(
                json.dumps({"version": 1, "tokens": 400_000}),
                encoding="utf-8",
            )
            (data_dir / SERVER_PREFERENCE_FILES["contextCompactionSizes"]).write_text(
                json.dumps({"version": 1, "sizes": {"codex": 300_000, "pi": 600_000}}),
                encoding="utf-8",
            )
            multi_change = json.loads(json.dumps(base_server))
            multi_change["contextCompactionSizes"] = [
                {"provider": "antigravity", "tokens": None},
                {"provider": "claude", "tokens": None},
                {"provider": "codex", "tokens": 1_000_000},
            ]
            server_path.write_text(json.dumps(multi_change, indent=2) + "\n", encoding="utf-8")
            diff_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            rendered = render_plan(diff_plan)
            self.assertIn("+ contextCompactionSizes.antigravity: null", rendered)
            self.assertIn("~ contextCompactionSizes.claude: 400000 -> null", rendered)
            self.assertIn("~ contextCompactionSizes.codex: 300000 -> 1000000", rendered)
            self.assertIn("- contextCompactionSizes.pi: 600000", rendered)
            self.assertNotIn("sha256:", rendered)

            (data_dir / SERVER_PREFERENCE_FILES["claudeCompactWindow"]).write_text(
                json.dumps({"version": 1, "tokens": None}),
                encoding="utf-8",
            )
            (data_dir / SERVER_PREFERENCE_FILES["contextCompactionSizes"]).write_text(
                json.dumps({"version": 1, "sizes": {"antigravity": None, "codex": 1_000_000}}),
                encoding="utf-8",
            )
            synced_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(synced_plan.operations, ())
            self.assertEqual(synced_plan.local_fingerprint, synced_plan.remote_fingerprint)

    def test_plan_ignores_workflow_builder_and_allows_user_agent_with_same_name(self) -> None:
        password = "plan-wb-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "INSERT INTO projection_agents VALUES (?, 'thr-wb', 'gpt-6-sol', '2026-12-11T10:00:00Z', 99, ?, 2)",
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
                            "model": "gpt-6-sol",
                            "reasoningEffort": "high",
                            "notifications": False,
                            "access": "full",
                            "computerUse": False,
                            "memory": False,
                            "threadId": "thr-wb",
                            "workspacePath": str(data_dir / "workspaces" / WORKFLOW_BUILDER_AGENT_ID),
                            "preview": "No messages yet",
                            "updatedAt": "2026-12-11T10:00:00Z",
                        }
                    ),
                ),
            )
            conn.commit()
            conn.close()

            noop_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(noop_plan.operations, ())

            user_wb_dir = cfg_dir / "agents" / "custom-workflow-builder"
            user_wb_dir.mkdir(parents=True)
            (user_wb_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "name": "Workflow builder",
                        "title": "User Workflow Builder",
                        "description": "",
                        "avatarSeed": "custom-wb-seed",
                        "avatarHue": None,
                        "avatar": None,
                        "provider": "codex",
                        "model": "gpt-6-luna",
                        "reasoningEffort": "low",
                        "notifications": True,
                        "skills": [],
                        "mcpServers": [],
                        "files": None,
                        "routines": [],
                        "preferences": {
                            "access": "full",
                            "computerUse": True,
                            "autoApprove": True,
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            create_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(len(create_plan.operations), 1)
            op = create_plan.operations[0]
            self.assertEqual(op.action, "create")
            self.assertEqual(op.resource_type, "agent")
            self.assertEqual(op.key, "custom-workflow-builder")
            self.assertIsNone(op.remote_id)

    def test_plan_aggregates_multiple_missing_skills_and_cross_file_validation_errors(self) -> None:
        password = "plan-multi-err-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["skills"] = ["chat-followups", "missing-alpha"]
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            meta_b_path = cfg_dir / "agents" / "agent-b" / "metadata.json"
            meta_b = json.loads(meta_b_path.read_text(encoding="utf-8"))
            meta_b["skills"] = ["deep-research-team"]
            meta_b["mcpServers"] = ["ghost-mcp"]
            meta_b["preferences"]["apiKeyNames"] = ["MISSING_KEY"]
            meta_b_path.write_text(json.dumps(meta_b, indent=2) + "\n", encoding="utf-8")

            channels_path = cfg_dir / "channels.json"
            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            ghost_member_idx = len(channels[0]["members"])
            channels[0]["members"].append("ghost-agent")
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

            server_path = cfg_dir / "server.json"
            server = json.loads(server_path.read_text(encoding="utf-8"))
            server["bogusKey"] = True
            server["contextCompactionSizes"] = [{"provider": "bogus-provider", "tokens": 300_000}]
            server_path.write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")

            with self.assertRaises(PlanError) as ctx:
                load_desired_state(cfg_dir)

            expected_fragments = [
                "agents/agent-a/metadata.json.skills[0]: shared skill 'chat-followups' not found under skills/",
                "agents/agent-a/metadata.json.skills[1]: shared skill 'missing-alpha' not found under skills/",
                "agents/agent-b/metadata.json.skills[0]: shared skill 'deep-research-team' not found under skills/",
                f"channels.json[0].members[{ghost_member_idx}]: unknown agent key 'ghost-agent'",
                "agents/agent-b/metadata.json.mcpServers: unknown MCP server 'ghost-mcp'",
                "server.json: unknown preference key 'bogusKey'",
                "server.json.contextCompactionSizes: unknown provider 'bogus-provider'",
                "agents/agent-b/metadata.json.preferences.apiKeyNames: 'MISSING_KEY' is missing from vault.json api_keys",
            ]
            self.assertEqual(list(ctx.exception.errors), expected_fragments)

            plan_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(plan_res.returncode, 1)
            self.assertTrue(plan_res.stderr.startswith(f"error: found {len(expected_fragments)} errors:\n"))
            for fragment in expected_fragments:
                self.assertIn(f"  - {fragment}\n", plan_res.stderr)

            fmt_res = self._run_cli(["fmt", "--dir", str(cfg_dir), "--check"], cwd=root)
            self.assertEqual(fmt_res.returncode, 1)
            self.assertTrue(fmt_res.stderr.startswith(f"error: found {len(expected_fragments)} errors:\n"))

            shutil.rmtree(cfg_dir / "agents")
            with self.assertRaises(PlanError) as missing_agents_ctx:
                load_desired_state(cfg_dir)
            self.assertTrue(
                any("missing required agents directory" in err for err in missing_agents_ctx.exception.errors)
            )
            self.assertFalse(
                any("unknown agent key" in err for err in missing_agents_ctx.exception.errors)
            )

            single_cfg = root / "single-err-cfg"
            single_cfg.mkdir()
            self._run_cli(
                ["export", "--output", str(single_cfg), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            single_meta_path = single_cfg / "agents" / "agent-a" / "metadata.json"
            single_meta = json.loads(single_meta_path.read_text(encoding="utf-8"))
            single_meta["skills"] = ["chat-followups"]
            single_meta_path.write_text(json.dumps(single_meta, indent=2) + "\n", encoding="utf-8")
            single_res = self._run_cli(
                ["plan", "--dir", str(single_cfg), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(single_res.returncode, 1)
            self.assertEqual(
                single_res.stderr,
                "error: agents/agent-a/metadata.json.skills[0]: shared skill 'chat-followups' not found under skills/\n",
            )

    def test_plan_aggregates_multiple_match_and_workspace_skill_collision_errors(self) -> None:
        password = "plan-multi-match-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            shared_a = cfg_dir / "skills" / "skill-one"
            shared_a.mkdir(parents=True)
            (shared_a / "SKILL.md").write_text("# skill-one\n", encoding="utf-8")
            shared_b = cfg_dir / "skills" / "skill-two"
            shared_b.mkdir(parents=True)
            (shared_b / "SKILL.md").write_text("# skill-two\n", encoding="utf-8")

            ws_a = data_dir / "workspaces" / "agent-a"
            ws_b = data_dir / "workspaces" / "agent-b"
            ws_b.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            raw_b = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-b'").fetchone()[0]
            )
            raw_b["workspacePath"] = str(ws_b)
            conn.execute(
                "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-b'",
                (json.dumps(raw_b),),
            )
            conn.commit()
            conn.close()

            for ws, slug in ((ws_a, "skill-one"), (ws_b, "skill-two")):
                sdir = ws / ".agents" / "skills" / slug
                sdir.mkdir(parents=True, exist_ok=True)
                (sdir / "SKILL.md").write_text(f"# {slug}\n", encoding="utf-8")
                (sdir / ".openbot-managed.json").write_text('{"managed": true}\n', encoding="utf-8")

            for key, slug in (("agent-a", "skill-one"), ("agent-b", "skill-two")):
                meta_path = cfg_dir / "agents" / key / "metadata.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta["skills"] = [slug]
                meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

            with self.assertRaises(PlanError) as ws_ctx:
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(len(ws_ctx.exception.errors), 2)
            self.assertIn("skill 'skill-one' collides with OpenBot-managed skill", ws_ctx.exception.errors[0])
            self.assertIn("skill 'skill-two' collides with OpenBot-managed skill", ws_ctx.exception.errors[1])

            for key in ("agent-a", "agent-b"):
                meta_path = cfg_dir / "agents" / key / "metadata.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta["skills"] = []
                meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

            binding_path(cfg_dir).unlink()
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "INSERT INTO projection_agents VALUES ('agent-a-dup', NULL, 'gpt-6-luna', '2026-12-05T01:00:00Z', 10, ?, 1)",
                (json.dumps({"id": "agent-a-dup", "name": "Agent A"}),),
            )
            conn.execute(
                "INSERT INTO projection_agents VALUES ('agent-b-dup', NULL, 'gpt-6-luna', '2026-12-05T01:00:00Z', 11, ?, 1)",
                (json.dumps({"id": "agent-b-dup", "name": "Agent B"}),),
            )
            conn.commit()
            conn.close()

            with self.assertRaises(PlanError) as match_ctx:
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(len(match_ctx.exception.errors), 2)
            self.assertIn("agent 'agent-a'", match_ctx.exception.errors[0])
            self.assertIn("agent 'agent-b'", match_ctx.exception.errors[1])

    def test_property_validation_error_aggregation_exact_count_and_no_fail_fast(self) -> None:
        rng = random.Random(20261212)
        password = "plan-prop-err-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            base_cfg = root / "base-cfg"
            base_cfg.mkdir()
            exp = self._run_cli(
                ["export", "--output", str(base_cfg), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            for trial in range(15):
                cfg_dir = root / f"trial-{trial}"
                shutil.copytree(base_cfg, cfg_dir)
                expected_substrings: list[str] = []

                missing_a = [f"missing-a-{trial}-{i}" for i in range(rng.randint(0, 3))]
                missing_b = [f"missing-b-{trial}-{i}" for i in range(rng.randint(0, 3))]
                bad_mcp = rng.choice([True, False])
                bad_api_key = rng.choice([True, False])
                bad_channel_member = rng.choice([True, False])
                bad_server_key = rng.choice([True, False])

                if not any([missing_a, missing_b, bad_mcp, bad_api_key, bad_channel_member, bad_server_key]):
                    missing_a = [f"missing-a-{trial}-0"]

                meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
                meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
                meta_a["skills"] = list(missing_a)
                for idx, slug in enumerate(missing_a):
                    expected_substrings.append(
                        f"agents/agent-a/metadata.json.skills[{idx}]: shared skill {slug!r} not found under skills/"
                    )
                meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

                meta_b_path = cfg_dir / "agents" / "agent-b" / "metadata.json"
                meta_b = json.loads(meta_b_path.read_text(encoding="utf-8"))
                meta_b["skills"] = list(missing_b)
                for idx, slug in enumerate(missing_b):
                    expected_substrings.append(
                        f"agents/agent-b/metadata.json.skills[{idx}]: shared skill {slug!r} not found under skills/"
                    )
                if bad_mcp:
                    meta_b["mcpServers"] = [f"unknown-mcp-{trial}"]
                    expected_substrings.append(
                        f"agents/agent-b/metadata.json.mcpServers: unknown MCP server 'unknown-mcp-{trial}'"
                    )
                if bad_api_key:
                    meta_b["preferences"]["apiKeyNames"] = [f"MISSING_KEY_{trial}"]
                    expected_substrings.append(
                        f"agents/agent-b/metadata.json.preferences.apiKeyNames: 'MISSING_KEY_{trial}' is missing from vault.json api_keys"
                    )
                meta_b_path.write_text(json.dumps(meta_b, indent=2) + "\n", encoding="utf-8")

                if bad_channel_member:
                    channels_path = cfg_dir / "channels.json"
                    channels = json.loads(channels_path.read_text(encoding="utf-8"))
                    member_idx = len(channels[0]["members"])
                    channels[0]["members"].append(f"ghost-{trial}")
                    channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
                    expected_substrings.append(
                        f"channels.json[0].members[{member_idx}]: unknown agent key 'ghost-{trial}'"
                    )

                if bad_server_key:
                    server_path = cfg_dir / "server.json"
                    server = json.loads(server_path.read_text(encoding="utf-8"))
                    server[f"badPref{trial}"] = 123
                    server_path.write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")
                    expected_substrings.append(
                        f"server.json: unknown preference key 'badPref{trial}'"
                    )

                with self.assertRaises(PlanError) as ctx:
                    load_desired_state(cfg_dir)

                self.assertEqual(len(ctx.exception.errors), len(expected_substrings))
                self.assertEqual(set(ctx.exception.errors), set(expected_substrings))
                rendered_error = str(ctx.exception)
                if len(expected_substrings) == 1:
                    self.assertEqual(rendered_error, expected_substrings[0])
                else:
                    self.assertTrue(
                        rendered_error.startswith(f"found {len(expected_substrings)} errors:\n")
                    )
                    for item in expected_substrings:
                        self.assertIn(f"  - {item}", rendered_error)

    def test_plan_and_fmt_reject_one_time_and_inactive_routines_and_ignore_local_unmanaged_drift(self) -> None:
        password = "plan-once-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-local-once', 'agent-a', 'Local Once', 'Remind', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-local-once', 'r-local-once', '{\"kind\":\"once\",\"date\":\"2026-12-20\",\"time\":\"09:00\"}', '2026-12-20T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-local-once', 'r-local-once', 'agent-a', 'agent-b', 'once link', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-local-once', 42.0, 24.0, '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-local-paused-auto', 'agent-a', 'Local Completion Callback', 'Manual local completion event only', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-local-paused-auto', 'r-local-paused-auto', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-local-paused', 'r-local-paused-auto', 'agent-a', 'agent-b', 'paused link', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-local-paused-auto', 52.0, 34.0, '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-local-once', 'ch-1', 'Channel Local Once', 'Once', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-local-once', 'cr-local-once', '{\"kind\":\"once\",\"date\":\"2026-12-20\",\"time\":\"10:00\"}', '2026-12-20T10:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-local-paused', 'ch-1', 'Channel Local Paused', 'Paused', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-local-paused', 'cr-local-paused', '{\"kind\":\"daily\",\"time\":\"10:00\"}', '2026-12-06T10:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.commit()
            conn.close()

            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("UPDATE projection_agent_routines SET active = 0 WHERE routine_id = 'r-local-once'")
            conn.execute("UPDATE projection_channel_routines SET active = 0 WHERE routine_id = 'cr-local-once'")
            conn.execute(
                "UPDATE projection_agent_routines SET name = 'Edited Callback', instruction = 'Changed' WHERE routine_id = 'r-local-paused-auto'"
            )
            conn.execute(
                "UPDATE projection_channel_routines SET name = 'Edited Channel Paused' WHERE routine_id = 'cr-local-paused'"
            )
            conn.commit()
            conn.close()

            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("UPDATE projection_agent_routines SET active = 1 WHERE routine_id = 'r-local-paused-auto'")
            conn.commit()
            conn.close()
            drift_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                [(op.resource_type, op.key, op.action) for op in drift_plan.operations],
                [("agent", "agent-a", "update"), ("settings", "settings", "update")],
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("UPDATE projection_agent_routines SET active = 0 WHERE routine_id = 'r-local-paused-auto'")
            conn.execute("UPDATE projection_agent_routines SET active = 0 WHERE routine_id = 'r-daily'")
            conn.commit()
            conn.close()
            paused_managed_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                [(op.resource_type, op.key, op.action) for op in paused_managed_plan.operations],
                [("agent", "agent-a", "update"), ("settings", "settings", "update")],
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("UPDATE projection_agent_routines SET active = 1 WHERE routine_id = 'r-daily'")
            conn.commit()
            conn.close()
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["oneTimeRoutines"] = [
                {
                    "key": "a-once-key",
                    "name": "Once",
                    "instruction": "Once",
                    "active": True,
                    "timezone": "UTC",
                    "schedule": {"kind": "once", "date": "2026-12-20", "time": "09:00"},
                }
            ]
            meta_a["routines"].append(
                {
                    "key": "a-inline-once",
                    "name": "Inline Once",
                    "instruction": "Once",
                    "active": False,
                    "timezone": "UTC",
                    "schedule": {"kind": "once", "date": "2026-12-21", "time": "09:00"},
                }
            )
            meta_a["routines"].append(
                {
                    "key": "a-inline-paused",
                    "name": "Inline Paused",
                    "instruction": "Paused",
                    "active": False,
                    "timezone": "UTC",
                    "schedule": {"kind": "daily", "time": "09:00"},
                }
            )
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            channels_path = cfg_dir / "channels.json"
            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            channels[0]["oneTimeRoutines"] = []
            channels[0]["routines"].append(
                {
                    "key": "ch-inline-once",
                    "name": "Channel Inline Once",
                    "instruction": "Once",
                    "active": True,
                    "timezone": "UTC",
                    "schedule": {"kind": "once", "date": "2026-12-22", "time": "10:00"},
                }
            )
            channels[0]["routines"].append(
                {
                    "key": "ch-inline-paused",
                    "name": "Channel Inline Paused",
                    "instruction": "Paused",
                    "active": False,
                    "timezone": "UTC",
                    "schedule": {"kind": "daily", "time": "10:00"},
                }
            )
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

            with self.assertRaises(PlanError) as ctx:
                load_desired_state(cfg_dir)
            self.assertEqual(len(ctx.exception.errors), 7)
            joined = "\n".join(ctx.exception.errors)
            self.assertIn("agents/agent-a/metadata.json.routines[1].active: inactive routines (active=false) are not supported", joined)
            self.assertIn("agents/agent-a/metadata.json.routines[1].schedule.kind: one-time routines ('once') are not supported", joined)
            self.assertIn("agents/agent-a/metadata.json.routines[2].active: inactive routines (active=false) are not supported", joined)
            self.assertIn("agents/agent-a/metadata.json.oneTimeRoutines: one-time routines are not supported", joined)
            self.assertIn("channels.json[0].routines[1].schedule.kind: one-time routines ('once') are not supported", joined)
            self.assertIn("channels.json[0].routines[2].active: inactive routines (active=false) are not supported", joined)
            self.assertIn("channels.json[0].oneTimeRoutines: one-time routines are not supported", joined)

            fmt_res = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], cwd=root)
            self.assertEqual(fmt_res.returncode, 1)
            self.assertIn("one-time routines", fmt_res.stderr)
            self.assertIn("inactive routines", fmt_res.stderr)

            plan_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password, "--no-color"],
                cwd=root,
            )
            self.assertEqual(plan_res.returncode, 1)
            self.assertIn("one-time routines", plan_res.stderr)
            self.assertIn("inactive routines", plan_res.stderr)

    def test_plan_and_fmt_reject_non_boolean_allow_new_chat_and_default_true(self) -> None:
        password = "plan-allow-new-chat-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            server_path = cfg_dir / "server.json"
            server_obj = json.loads(server_path.read_text(encoding="utf-8"))
            self.assertIs(server_obj["agentDefaults"]["allowNewChat"], True)

            server_obj["agentDefaults"].pop("allowNewChat")
            server_path.write_text(json.dumps(server_obj, indent=2) + "\n", encoding="utf-8")
            desired = load_desired_state(cfg_dir)
            self.assertIs(desired.server["agentDefaults"]["allowNewChat"], True)

            for bad_value in ("true", "false", 1, 0, None, []):
                server_bad = json.loads(server_path.read_text(encoding="utf-8"))
                server_bad["agentDefaults"]["allowNewChat"] = bad_value
                server_path.write_text(json.dumps(server_bad, indent=2) + "\n", encoding="utf-8")

                meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
                meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
                meta_a["preferences"]["allowNewChat"] = bad_value
                meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

                with self.assertRaises(PlanError) as ctx:
                    load_desired_state(cfg_dir)
                self.assertIn(
                    "server.json.agentDefaults.allowNewChat: expected boolean",
                    ctx.exception.errors,
                    msg=f"server.json accepted {bad_value!r}",
                )
                self.assertIn(
                    "agents/agent-a/metadata.json.preferences.allowNewChat: expected boolean",
                    ctx.exception.errors,
                    msg=f"metadata.json accepted {bad_value!r}",
                )

            fmt_res = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], cwd=root)
            self.assertEqual(fmt_res.returncode, 1)
            self.assertIn("server.json.agentDefaults.allowNewChat: expected boolean", fmt_res.stderr)
            self.assertIn("agents/agent-a/metadata.json.preferences.allowNewChat: expected boolean", fmt_res.stderr)

            plan_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password, "--no-color"],
                cwd=root,
            )
            self.assertEqual(plan_res.returncode, 1)
            self.assertIn("server.json.agentDefaults.allowNewChat: expected boolean", plan_res.stderr)
            self.assertIn("agents/agent-a/metadata.json.preferences.allowNewChat: expected boolean", plan_res.stderr)

    def test_channel_retry_rule_and_parallel_limit_validation_defaults_and_rendering(self) -> None:
        example_desired = load_desired_state(PROJECT_ROOT / "example")
        example_channels = {str(c["key"]): c for c in example_desired.channels}
        self.assertEqual(example_channels["code-review"].get("retryRule"), "backup")
        self.assertEqual(example_channels["code-review"].get("parallelLimit"), 4)
        self.assertNotIn("retryRule", example_channels["engineering"])
        self.assertNotIn("parallelLimit", example_channels["engineering"])

        password = "plan-channel-retry-parallel-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            channels_path = cfg_dir / "channels.json"
            original_channels = json.loads(channels_path.read_text(encoding="utf-8"))
            self.assertNotIn("retryRule", original_channels[0])
            self.assertNotIn("parallelLimit", original_channels[0])

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            ch_db = json.loads(
                conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
            )
            ch_db["retryRule"] = "wait"
            ch_db["parallelLimit"] = 2
            conn.execute(
                "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                (json.dumps(ch_db),),
            )
            conn.commit()
            conn.close()

            default_db_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(default_db_plan.operations, ())
            self.assertEqual(default_db_plan.local_fingerprint, default_db_plan.remote_fingerprint)

            explicit_defaults = json.loads(json.dumps(original_channels))
            explicit_defaults[0]["retryRule"] = "wait"
            explicit_defaults[0]["parallelLimit"] = 2
            channels_path.write_text(json.dumps(explicit_defaults, indent=2) + "\n", encoding="utf-8")
            explicit_default_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(explicit_default_plan.operations, ())
            self.assertEqual(explicit_default_plan.local_fingerprint, default_db_plan.local_fingerprint)

            updated = json.loads(json.dumps(original_channels))
            updated[0]["retryRule"] = "backup"
            updated[0]["parallelLimit"] = 6
            updated.append(
                {
                    "key": "ch-new",
                    "name": "new-room",
                    "title": "",
                    "instructions": "",
                    "members": ["agent-a"],
                    "lead": None,
                    "retryRule": "lead",
                    "parallelLimit": 1,
                    "image": None,
                    "archived": False,
                    "routines": [],
                }
            )
            channels_path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
            update_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            rendered = render_plan(update_plan)
            self.assertIn('~ retryRule: null -> "backup"', rendered)
            self.assertIn("~ parallelLimit: null -> 6", rendered)
            self.assertIn('+ channel "ch-new"', rendered)
            self.assertIn('+ retryRule: "lead"', rendered)
            self.assertIn("+ parallelLimit: 1", rendered)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            ch_db["retryRule"] = "backup"
            ch_db["parallelLimit"] = 6
            conn.execute(
                "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                (json.dumps(ch_db),),
            )
            conn.commit()
            conn.close()

            channels_path.write_text(json.dumps(explicit_defaults, indent=2) + "\n", encoding="utf-8")
            revert_explicit_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            channels_path.write_text(json.dumps(original_channels, indent=2) + "\n", encoding="utf-8")
            revert_omitted_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(revert_explicit_plan.local_fingerprint, revert_omitted_plan.local_fingerprint)
            self.assertEqual(render_plan(revert_explicit_plan), render_plan(revert_omitted_plan))
            self.assertIn('~ retryRule: "backup" -> null', render_plan(revert_omitted_plan))
            self.assertIn("~ parallelLimit: 6 -> null", render_plan(revert_omitted_plan))

            for bad_retry in (None, "", "WAIT", "other", 1, True, []):
                bad = json.loads(json.dumps(original_channels))
                bad[0]["retryRule"] = bad_retry
                channels_path.write_text(json.dumps(bad, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError) as ctx:
                    load_desired_state(cfg_dir)
                self.assertIn(
                    "channels.json[0].retryRule: expected one of 'wait', 'backup', 'lead'",
                    ctx.exception.errors,
                    msg=f"accepted bad retryRule {bad_retry!r}",
                )

            for bad_parallel in (None, True, False, 0, -1, 9, 2.5, "4", []):
                bad = json.loads(json.dumps(original_channels))
                bad[0]["parallelLimit"] = bad_parallel
                channels_path.write_text(json.dumps(bad, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError) as ctx:
                    load_desired_state(cfg_dir)
                self.assertIn(
                    "channels.json[0].parallelLimit: expected integer between 1 and 8",
                    ctx.exception.errors,
                    msg=f"accepted bad parallelLimit {bad_parallel!r}",
                )

            both_bad = json.loads(json.dumps(original_channels))
            both_bad[0]["retryRule"] = "invalid"
            both_bad[0]["parallelLimit"] = 0
            channels_path.write_text(json.dumps(both_bad, indent=2) + "\n", encoding="utf-8")

            fmt_res = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], cwd=root)
            self.assertEqual(fmt_res.returncode, 1)
            self.assertIn("channels.json[0].retryRule: expected one of 'wait', 'backup', 'lead'", fmt_res.stderr)
            self.assertIn("channels.json[0].parallelLimit: expected integer between 1 and 8", fmt_res.stderr)

            plan_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password, "--no-color"],
                cwd=root,
            )
            self.assertEqual(plan_res.returncode, 1)
            self.assertIn("channels.json[0].retryRule: expected one of 'wait', 'backup', 'lead'", plan_res.stderr)
            self.assertIn("channels.json[0].parallelLimit: expected integer between 1 and 8", plan_res.stderr)

    def test_agent_memory_source_validation_redaction_and_storage_repair_detection(self) -> None:
        password = "plan-memory-source-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            meta_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            original_meta = json.loads(meta_path.read_text(encoding="utf-8"))

            short_secret = "k1"
            short_meta = json.loads(json.dumps(original_meta))
            short_meta["preferences"] = {
                "autoApprove": True,
                "memorySource": {
                    "app": "hindsight",
                    "url": "http://a",
                    "apiKey": short_secret,
                },
            }
            meta_path.write_text(json.dumps(short_meta, indent=2) + "\n", encoding="utf-8")
            short_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            short_rendered = render_plan(short_plan)
            self.assertNotIn(f'"{short_secret}"', short_rendered)
            self.assertIn("sha256:", short_rendered)

            secret_v1 = "hs-very-secret-key-alpha"
            secret_v2 = "hs-very-secret-key-beta"
            full_meta = json.loads(json.dumps(original_meta))
            full_meta["preferences"]["memorySource"] = {
                "app": "hindsight",
                "url": "http://localhost:8888/mcp",
                "apiKey": secret_v1,
                "bankId": "my-bank",
            }
            meta_path.write_text(json.dumps(full_meta, indent=2) + "\n", encoding="utf-8")
            update_rendered = render_plan(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            )
            self.assertNotIn(secret_v1, update_rendered)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            db_agent = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'").fetchone()[0]
            )
            db_agent["memory"] = True
            db_agent["memorySource"] = {
                "app": "hindsight",
                "mcpServerId": "memory-hindsight-agent-a",
                "bankId": "my-bank",
            }
            conn.execute(
                "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-a'",
                (json.dumps(db_agent),),
            )
            conn.execute(
                """
                INSERT INTO projection_mcp_servers (
                    mcp_server_id, name, transport, enabled, command, args_json,
                    env_json, env_passthrough_json, working_directory, url, headers_json,
                    position, created_at, updated_at
                ) VALUES (
                    'memory-hindsight-agent-a', 'Hindsight memory-agent-a', 'http', 0,
                    '', '[]', '[]', '[]', '',
                    'http://localhost:8888/mcp#account-memory-agent-a', ?,
                    5, '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z'
                )
                """,
                (json.dumps([{"key": "Authorization", "value": f"Bearer {secret_v1}"}]),),
            )
            conn.commit()
            conn.close()

            repair_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            repair_rendered = render_plan(repair_plan)
            self.assertIn("memorySourceStorage", repair_rendered)
            self.assertIn("memorySourceServer", repair_rendered)
            self.assertIn("memorySourceAccess", repair_rendered)
            self.assertNotIn(secret_v1, repair_rendered)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "UPDATE projection_mcp_servers SET enabled = 1 WHERE mcp_server_id = 'memory-hindsight-agent-a'"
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
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            clean_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(clean_plan.operations, ())

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                """
                INSERT INTO projection_mcp_servers (
                    mcp_server_id, name, transport, enabled, command, args_json,
                    env_json, env_passthrough_json, working_directory, url, headers_json,
                    position, created_at, updated_at
                ) VALUES (
                    'memory-mem0-agent-a', 'Mem0 memory-agent-a', 'http', 1,
                    '', '[]', '[]', '[]', '',
                    'https://mcp.mem0.ai/mcp/#account-memory-agent-a', '[]',
                    6, '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z'
                )
                """
            )
            conn.commit()
            conn.close()
            other_app_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            other_app_rendered = render_plan(other_app_plan)
            self.assertIn("memorySourceStorage", other_app_rendered)
            self.assertIn("staleMemoryServer:mem0", other_app_rendered)
            self.assertNotIn(secret_v1, other_app_rendered)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("DELETE FROM projection_mcp_servers WHERE mcp_server_id = 'memory-mem0-agent-a'")
            conn.commit()
            conn.close()
            (data_dir / MCP_ACCESS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "revision": 2,
                        "servers": {
                            "memory-hindsight-agent-a": {"agents": [], "everyone": "use", "roles": {}},
                            "memory-mem0-agent-a": {"agents": [], "everyone": "use", "roles": {}},
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            other_access_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertIn("staleMemoryAccess:mem0", render_plan(other_access_plan))

            off_meta = json.loads(json.dumps(original_meta))
            off_meta["preferences"]["memory"] = False
            meta_path.write_text(json.dumps(off_meta, indent=2) + "\n", encoding="utf-8")
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            stale_off_agent = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'").fetchone()[0]
            )
            stale_off_agent["memory"] = False
            stale_off_agent["memorySource"] = {
                "app": "hindsight",
                "mcpServerId": "memory-hindsight-agent-a",
            }
            conn.execute(
                "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-a'",
                (json.dumps(stale_off_agent),),
            )
            conn.commit()
            conn.close()
            stale_off_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            stale_off_rendered = render_plan(stale_off_plan)
            self.assertIn("memorySourceStorage", stale_off_rendered)
            self.assertIn("staleMemorySource", stale_off_rendered)
            self.assertIn("staleMemoryServer:hindsight", stale_off_rendered)
            self.assertIn("staleMemoryAccess:mem0", stale_off_rendered)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-a'",
                (json.dumps(db_agent),),
            )
            conn.commit()
            conn.close()
            (data_dir / MCP_ACCESS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "revision": 3,
                        "servers": {
                            "memory-hindsight-agent-a": {"agents": [], "everyone": "use", "roles": {}},
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            full_meta["preferences"]["memorySource"]["apiKey"] = secret_v2
            meta_path.write_text(json.dumps(full_meta, indent=2) + "\n", encoding="utf-8")
            rotate_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            rotate_rendered = render_plan(rotate_plan)
            self.assertEqual(len(rotate_plan.operations), 1)
            self.assertNotIn(secret_v1, rotate_rendered)
            self.assertNotIn(secret_v2, rotate_rendered)

            invalid_cases: list[tuple[dict[str, object], str]] = [
                ({"memory": "hindsight"}, "preferences.memory: expected boolean"),
                (
                    {"memory": False, "memorySource": {"app": "hindsight"}},
                    "preferences: cannot set both memory=false and memorySource",
                ),
                ({"memorySource": "hindsight"}, "preferences.memorySource: expected JSON object"),
                ({"memorySource": None}, "preferences.memorySource: expected JSON object"),
                (
                    {"memorySource": {"app": "hindsight", "bank_id": "x"}},
                    "preferences.memorySource: unexpected key 'bank_id'",
                ),
                (
                    {"memorySource": {"app": "other"}},
                    "preferences.memorySource.app: expected one of 'hindsight', 'mem0'",
                ),
                (
                    {
                        "memorySource": {
                            "app": "other",
                            "url": "http://localhost:8888/mcp",
                            "apiKey": "hs-key",
                            "bankId": "my-bank",
                        }
                    },
                    "preferences.memorySource.app: expected one of 'hindsight', 'mem0'",
                ),
                (
                    {"memorySource": {"app": "hindsight", "url": "http://user:pass@localhost:8888/mcp"}},
                    "preferences.memorySource.url:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "url": "http://@localhost:8888/mcp"}},
                    "preferences.memorySource.url:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "url": "http://localhost:8888/mcp#frag"}},
                    "preferences.memorySource.url:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "url": "http://localhost:8888/mc\np"}},
                    "preferences.memorySource.url:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "url": "ftp://localhost:8888/mcp"}},
                    "preferences.memorySource.url:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "url": "http://localhost:99999/mcp"}},
                    "preferences.memorySource.url:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "url": "http://local host/mcp"}},
                    "preferences.memorySource.url:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "url": "http://localhost/" + "a" * 2000}},
                    "preferences.memorySource.url:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "apiKey": " "}},
                    "preferences.memorySource.apiKey:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "apiKey": "bad\nkey"}},
                    "preferences.memorySource.apiKey:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "bankId": " lead"}},
                    "preferences.memorySource.bankId:",
                ),
                (
                    {"memorySource": {"app": "hindsight", "bankId": "b" * 129}},
                    "preferences.memorySource.bankId:",
                ),
                (
                    {"memorySource": {"app": "mem0", "url": "http://localhost:8888/mcp"}},
                    "preferences.memorySource.url: custom URL is only supported for 'hindsight'",
                ),
                (
                    {"memorySource": {"app": "mem0", "apiKey": "secret"}},
                    "preferences.memorySource.apiKey: API key is only supported for 'hindsight'",
                ),
                (
                    {"memorySource": {"app": "mem0", "bankId": "bank-1"}},
                    "preferences.memorySource.bankId: bankId is only supported for 'hindsight'",
                ),
            ]
            for bad_prefs, expected_substr in invalid_cases:
                bad_meta = json.loads(json.dumps(original_meta))
                bad_meta["preferences"] = {"autoApprove": True, **bad_prefs}
                meta_path.write_text(json.dumps(bad_meta, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=f"accepted {bad_prefs!r}") as ctx:
                    load_desired_state(cfg_dir)
                self.assertTrue(
                    any(expected_substr in err for err in ctx.exception.errors),
                    msg=f"expected {expected_substr!r} in {ctx.exception.errors!r} for {bad_prefs!r}",
                )

            multi_bad = json.loads(json.dumps(original_meta))
            multi_bad["preferences"] = {
                "autoApprove": True,
                "memorySource": {
                    "app": "hindsight",
                    "url": "ftp://bad",
                    "apiKey": "",
                    "bankId": " bad ",
                },
            }
            meta_path.write_text(json.dumps(multi_bad, indent=2) + "\n", encoding="utf-8")
            fmt_res = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], cwd=root)
            self.assertEqual(fmt_res.returncode, 1)
            self.assertIn("preferences.memorySource.url:", fmt_res.stderr)
            self.assertIn("preferences.memorySource.apiKey:", fmt_res.stderr)
            self.assertIn("preferences.memorySource.bankId:", fmt_res.stderr)

            plan_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password, "--no-color"],
                cwd=root,
            )
            self.assertEqual(plan_res.returncode, 1)
            self.assertIn("preferences.memorySource.url:", plan_res.stderr)
            self.assertIn("preferences.memorySource.apiKey:", plan_res.stderr)
            self.assertIn("preferences.memorySource.bankId:", plan_res.stderr)

    def test_server_skill_limit_validation_defaults_and_rendering(self) -> None:
        example_desired = load_desired_state(PROJECT_ROOT / "example")
        self.assertEqual(
            example_desired.server["skillLimit"],
            {"limit": DEFAULT_AGENT_SKILL_LIMIT},
        )

        password = "plan-skill-limit-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            server_path = cfg_dir / "server.json"
            base_server = json.loads(server_path.read_text(encoding="utf-8"))
            self.assertEqual(base_server["skillLimit"], {"limit": DEFAULT_AGENT_SKILL_LIMIT})

            omitted_server = {k: v for k, v in base_server.items() if k != "skillLimit"}
            server_path.write_text(json.dumps(omitted_server, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            skill_limit_file = data_dir / SERVER_PREFERENCE_FILES["skillLimit"]
            skill_limit_file.write_text(json.dumps({"version": 1, "limit": 256}), encoding="utf-8")
            revert_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                [(op.resource_type, op.key, op.action) for op in revert_plan.operations],
                [("server", "server", "update")],
            )
            self.assertIn('~ skillLimit: {"limit": 256} -> {"limit": 128}', render_plan(revert_plan))

            skill_limit_file.unlink()
            for target_limit in AGENT_SKILL_LIMITS:
                updated = {**base_server, "skillLimit": {"limit": target_limit}}
                server_path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
                plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                if target_limit == DEFAULT_AGENT_SKILL_LIMIT:
                    self.assertEqual(plan.operations, ())
                else:
                    self.assertEqual(len(plan.operations), 1)
                    self.assertIn(
                        f'~ skillLimit: {{"limit": 128}} -> {{"limit": {target_limit}}}',
                        render_plan(plan),
                    )

            invalid_cases: list[tuple[object, str]] = [
                (128, "server.json.skillLimit: expected JSON object"),
                (None, "server.json.skillLimit: expected JSON object"),
                ([], "server.json.skillLimit: expected JSON object"),
                ({}, "server.json.skillLimit: missing required key 'limit'"),
                ({"max": 128}, "server.json.skillLimit: unexpected key 'max'"),
                ({"limit": 128, "extra": True}, "server.json.skillLimit: unexpected key 'extra'"),
                ({"limit": 0}, "server.json.skillLimit.limit: expected one of 32, 64, 128, 256"),
                ({"limit": 16}, "server.json.skillLimit.limit: expected one of 32, 64, 128, 256"),
                ({"limit": 512}, "server.json.skillLimit.limit: expected one of 32, 64, 128, 256"),
                ({"limit": True}, "server.json.skillLimit.limit: expected one of 32, 64, 128, 256"),
                ({"limit": False}, "server.json.skillLimit.limit: expected one of 32, 64, 128, 256"),
                ({"limit": "128"}, "server.json.skillLimit.limit: expected one of 32, 64, 128, 256"),
                ({"limit": 128.0}, "server.json.skillLimit.limit: expected one of 32, 64, 128, 256"),
                ({"limit": None}, "server.json.skillLimit.limit: expected one of 32, 64, 128, 256"),
            ]
            for bad_val, expected_substr in invalid_cases:
                bad_server = {**base_server, "skillLimit": bad_val}
                server_path.write_text(json.dumps(bad_server, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=f"accepted {bad_val!r}") as ctx:
                    load_desired_state(cfg_dir)
                self.assertTrue(
                    any(expected_substr in err for err in ctx.exception.errors),
                    msg=f"expected {expected_substr!r} in {ctx.exception.errors!r} for {bad_val!r}",
                )

            multi_bad = {**base_server, "skillLimit": {"limit": 999, "extra": 1}}
            server_path.write_text(json.dumps(multi_bad, indent=2) + "\n", encoding="utf-8")
            fmt_res = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], cwd=root)
            self.assertEqual(fmt_res.returncode, 1)
            self.assertIn("server.json.skillLimit: unexpected key 'extra'", fmt_res.stderr)
            self.assertIn("server.json.skillLimit.limit: expected one of 32, 64, 128, 256", fmt_res.stderr)

            plan_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password, "--no-color"],
                cwd=root,
            )
            self.assertEqual(plan_res.returncode, 1)
            self.assertIn("server.json.skillLimit: unexpected key 'extra'", plan_res.stderr)
            self.assertIn("server.json.skillLimit.limit: expected one of 32, 64, 128, 256", plan_res.stderr)

    def test_channel_assignment_limit_validation_defaults_and_rendering(self) -> None:
        example_desired = load_desired_state(PROJECT_ROOT / "example")
        example_channels = {str(c["key"]): c for c in example_desired.channels}
        self.assertEqual(example_channels["code-review"].get("assignmentLimit"), 16)
        self.assertNotIn("assignmentLimit", example_channels["engineering"])

        password = "plan-channel-assignment-limit-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            channels_path = cfg_dir / "channels.json"
            original_channels = json.loads(channels_path.read_text(encoding="utf-8"))
            self.assertNotIn("assignmentLimit", original_channels[0])

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            ch_db = json.loads(
                conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
            )
            ch_db["assignmentLimit"] = 8
            conn.execute(
                "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                (json.dumps(ch_db),),
            )
            conn.commit()
            conn.close()

            default_db_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(default_db_plan.operations, ())
            self.assertEqual(default_db_plan.local_fingerprint, default_db_plan.remote_fingerprint)

            explicit_default = json.loads(json.dumps(original_channels))
            explicit_default[0]["assignmentLimit"] = 8
            channels_path.write_text(json.dumps(explicit_default, indent=2) + "\n", encoding="utf-8")
            explicit_default_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(explicit_default_plan.operations, ())
            self.assertEqual(explicit_default_plan.local_fingerprint, default_db_plan.local_fingerprint)

            updated = json.loads(json.dumps(original_channels))
            updated[0]["assignmentLimit"] = 20
            updated.append(
                {
                    "key": "ch-new",
                    "name": "new-room",
                    "title": "",
                    "instructions": "",
                    "members": ["agent-a"],
                    "lead": None,
                    "assignmentLimit": 64,
                    "image": None,
                    "archived": False,
                    "routines": [],
                }
            )
            channels_path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
            update_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            rendered = render_plan(update_plan)
            self.assertIn("~ assignmentLimit: null -> 20", rendered)
            self.assertIn('+ channel "ch-new"', rendered)
            self.assertIn("+ assignmentLimit: 64", rendered)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            ch_db["assignmentLimit"] = 20
            conn.execute(
                "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                (json.dumps(ch_db),),
            )
            conn.commit()
            conn.close()

            channels_path.write_text(json.dumps(explicit_default, indent=2) + "\n", encoding="utf-8")
            revert_explicit_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            channels_path.write_text(json.dumps(original_channels, indent=2) + "\n", encoding="utf-8")
            revert_omitted_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(revert_explicit_plan.local_fingerprint, revert_omitted_plan.local_fingerprint)
            self.assertEqual(render_plan(revert_explicit_plan), render_plan(revert_omitted_plan))
            self.assertIn("~ assignmentLimit: 20 -> null", render_plan(revert_omitted_plan))

            for bad_assignment in (None, True, False, 0, -1, 65, 8.0, "16", []):
                bad = json.loads(json.dumps(original_channels))
                bad[0]["assignmentLimit"] = bad_assignment
                channels_path.write_text(json.dumps(bad, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError) as ctx:
                    load_desired_state(cfg_dir)
                self.assertIn(
                    "channels.json[0].assignmentLimit: expected integer between 1 and 64",
                    ctx.exception.errors,
                    msg=f"accepted bad assignmentLimit {bad_assignment!r}",
                )

            multi_bad = json.loads(json.dumps(original_channels))
            multi_bad[0]["parallelLimit"] = 0
            multi_bad[0]["assignmentLimit"] = 65
            channels_path.write_text(json.dumps(multi_bad, indent=2) + "\n", encoding="utf-8")

            fmt_res = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], cwd=root)
            self.assertEqual(fmt_res.returncode, 1)
            self.assertIn("channels.json[0].parallelLimit: expected integer between 1 and 8", fmt_res.stderr)
            self.assertIn("channels.json[0].assignmentLimit: expected integer between 1 and 64", fmt_res.stderr)

            plan_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password, "--no-color"],
                cwd=root,
            )
            self.assertEqual(plan_res.returncode, 1)
            self.assertIn("channels.json[0].parallelLimit: expected integer between 1 and 8", plan_res.stderr)
            self.assertIn("channels.json[0].assignmentLimit: expected integer between 1 and 64", plan_res.stderr)

    def test_plan_webhook_routines_matching_drift_and_ambiguity(self) -> None:
        password = "plan-webhook-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-wh-1', 'agent-a', 'PR Review', 'Review opened PR', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'thread')"
            )
            conn.execute(
                "INSERT INTO projection_routine_webhooks VALUES ('r-wh-1', 'route-a-1', 'pull_request', ?, 'ZW5j', 'https://relay.example/wh/route-a-1', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                (json.dumps([{"pointer": "/action", "value": "opened"}]),),
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-wh-1', 'ch-1', 'Deploy Alert', 'Notify deploy', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_webhooks VALUES ('cr-wh-1', 'route-c-1', 'deploy', '[]', 'ZW5j', NULL, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.commit()
            conn.close()

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "UPDATE projection_routine_webhooks SET route_id = 'route-a-new', url = 'https://relay.example/wh/route-a-new' WHERE routine_id = 'r-wh-1'"
            )
            conn.execute(
                "UPDATE projection_channel_routine_webhooks SET url = 'https://relay.example/wh/route-c-1' WHERE routine_id = 'cr-wh-1'"
            )
            conn.commit()
            conn.close()

            no_diff = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(no_diff.operations, ())

            binding_path(cfg_dir).unlink()
            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            for routine in meta_a["routines"]:
                if routine["key"] == "r-wh-1":
                    routine["key"] = "friendly-pr-review"
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            name_matched = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(name_matched.operations, ())
            self.assertEqual(dict(name_matched.agent_webhook_routine_ids), {"friendly-pr-review": "r-wh-1"})

            for routine in meta_a["routines"]:
                if routine["key"] == "friendly-pr-review":
                    routine["webhook"]["filters"].append({"pointer": "/draft", "value": False})
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
            filter_diff = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual([(op.resource_type, op.key, op.action) for op in filter_diff.operations], [("agent", "agent-a", "update")])
            self.assertEqual([c.field for c in filter_diff.operations[0].changes], ["routines"])

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-wh-dup', 'agent-a', 'PR Review', 'Duplicate name', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_webhooks VALUES ('r-wh-dup', 'route-a-dup', NULL, '[]', 'ZW5j', NULL, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.commit()
            conn.close()

            with self.assertRaises(PlanError) as ambig_ctx:
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertIn("matches multiple existing OpenBot webhook routines", "\n".join(ambig_ctx.exception.errors))
