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
from openbot_setup.constants import OPENBOT_DB_FILENAME
from openbot_setup.errors import PlanError
from openbot_setup.instructions import read_workspace_instructions
from openbot_setup.planning import plan_openbot
from openbot_setup.safe_storage import encrypt_v10_base64
from test_export import CLI_BIN, _seed_full_openbot_dir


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
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))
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
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))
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
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))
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
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))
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
