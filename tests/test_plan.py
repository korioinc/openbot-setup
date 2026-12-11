from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openbot_setup.bindings import binding_path
from openbot_setup.constants import (
    DEFAULT_CONTEXT_COMPACTION_SIZE,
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
