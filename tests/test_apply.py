from __future__ import annotations

import base64
import copy
import io
import json
import os
import random
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from openbot_setup.apply import apply_openbot
from openbot_setup.bindings import binding_path, load_binding_cache, load_bindings
from openbot_setup.cli import _apply_complete_message, main as cli_main
from openbot_setup.constants import (
    AGENT_API_KEYS_DIRNAME,
    AGENT_METADATA_FILENAME,
    AGENT_NOTIFICATION_LEVELS_FILENAME,
    AGENT_SKILL_LIMITS,
    AGENTS_DIRNAME,
    APPROVAL_AUTOMATION_FILES,
    CHANNEL_ASSIGNMENT_LIMIT_MAX,
    CHANNEL_ASSIGNMENT_LIMIT_MIN,
    CHANNEL_PARALLEL_LIMIT_MAX,
    CHANNEL_PARALLEL_LIMIT_MIN,
    CHANNEL_RETRY_RULES,
    DEFAULT_AGENT_SKILL_LIMIT,
    DEFAULT_SERVER_PREFERENCES,
    MAX_AGENT_INSTRUCTIONS_CHARS,
    MCP_ACCESS_FILENAME,
    MCP_ACCESS_LEVELS,
    OPENBOT_DB_FILENAME,
    RUN_MARKER_FILENAME,
    SECRET_STORAGE_KEY_FILENAME,
    SERVER_PREFERENCE_FILES,
    SIDEBAR_IDENTIFIER_LIMIT,
    SIDEBAR_LAYOUT_FILENAME,
    SIDEBAR_MAX_FOLDER_DEPTH,
    SIDEBAR_PEOPLE_SECTION_ID,
    SIDEBAR_PIN_LIMIT,
    SIDEBAR_PINS_FILENAME,
    SIDEBAR_SECTIONS_LIMIT,
    SIDEBAR_SECTION_NAME_LIMIT,
    SIDEBAR_UNASSIGNED_SECTION_ID,
    VAULT_FILENAME,
    WEBHOOK_SECRET_PREFIX,
    WORKFLOW_BUILDER_AGENT_ID,
)
from openbot_setup.domain import (
    DesiredState,
    Plan,
    agent_memory_app_account_id,
    agent_memory_app_server_id,
    is_agent_memory_app_server_id,
    mcp_account_url,
)
from openbot_setup.errors import ApplyCancelled, ApplyError, PlanError
from openbot_setup.export import export_openbot
from openbot_setup.filesystem import ensure_directory, resolve_target_ownership
from openbot_setup.formatting import format_openbot
from openbot_setup.local_state import load_desired_state
from openbot_setup.openbot_db_writer import apply_database_changes, check_openbot_not_running
from openbot_setup.openbot_files import (
    is_uuid_v4,
    read_vault_record,
    resolve_sidebar_folder_parents,
    sidebar_folder_ancestors,
    sidebar_folder_tree_order,
    validate_sidebar_layout_payload,
)
from openbot_setup.planning import plan_openbot
from openbot_setup.rendering import render_plan
from openbot_setup.safe_storage import SafeStorageResolver, encrypt_obk1_base64
from test_export import CLI_BIN, _encrypt_host_secret, _seed_full_openbot_dir
from test_openbot_db import create_empty_v73_db


class _MutatingApproveStream:
    def __init__(self, target: Path, new_content: str) -> None:
        self._target = target
        self._new_content = new_content

    def readline(self) -> str:
        self._target.write_text(self._new_content, encoding="utf-8")
        return "yes\n"


def _assert_valid_agent_record(
    test_case: unittest.TestCase,
    payload: dict[str, Any],
    *,
    expected_id: str | None = None,
    expected_thread_id: str | None = None,
    check_thread_id_match: bool = False,
) -> None:
    agent_id = payload.get("id")
    test_case.assertIsInstance(agent_id, str)
    test_case.assertTrue(bool(agent_id))
    if expected_id is not None:
        test_case.assertEqual(agent_id, expected_id)
    workspace_path = payload.get("workspacePath")
    test_case.assertIsInstance(workspace_path, str)
    test_case.assertTrue(bool(workspace_path))
    test_case.assertIn("threadId", payload)
    thread_val = payload["threadId"]
    test_case.assertTrue(thread_val is None or isinstance(thread_val, str))
    if check_thread_id_match:
        test_case.assertEqual(thread_val, expected_thread_id)
    test_case.assertIsInstance(payload.get("preview"), str)
    test_case.assertIsInstance(payload.get("updatedAt"), str)
    test_case.assertIn("avatarHue", payload)
    hue = payload["avatarHue"]
    test_case.assertTrue(hue is None or (isinstance(hue, int) and not isinstance(hue, bool)))
    test_case.assertIn("avatarUrl", payload)
    avatar_url = payload["avatarUrl"]
    test_case.assertTrue(avatar_url is None or isinstance(avatar_url, str))
    test_case.assertIsInstance(payload.get("name"), str)
    test_case.assertIsInstance(payload.get("title"), str)
    test_case.assertIsInstance(payload.get("description"), str)
    test_case.assertIsInstance(payload.get("notifications"), bool)


def _assert_valid_channel_record(
    test_case: unittest.TestCase,
    payload: dict[str, Any],
    *,
    expected_id: str | None = None,
) -> None:
    channel_id = payload.get("id")
    test_case.assertIsInstance(channel_id, str)
    test_case.assertTrue(bool(channel_id))
    if expected_id is not None:
        test_case.assertEqual(channel_id, expected_id)
    name = payload.get("name")
    test_case.assertIsInstance(name, str)
    test_case.assertTrue(bool(name.strip()))
    test_case.assertIsInstance(payload.get("title"), str)
    test_case.assertIsInstance(payload.get("instructions"), str)
    members = payload.get("members")
    test_case.assertIsInstance(members, list)
    for member in members:
        test_case.assertIsInstance(member, dict)
        test_case.assertIsInstance(member.get("agentId"), str)
        test_case.assertTrue(bool(member.get("agentId")))
    lead_id = payload.get("leadAgentId")
    test_case.assertTrue(lead_id is None or isinstance(lead_id, str))
    if "retryRule" in payload:
        test_case.assertIn(payload["retryRule"], CHANNEL_RETRY_RULES)
    if "parallelLimit" in payload:
        parallel_limit = payload["parallelLimit"]
        test_case.assertIsInstance(parallel_limit, int)
        test_case.assertNotIsInstance(parallel_limit, bool)
        test_case.assertGreaterEqual(parallel_limit, CHANNEL_PARALLEL_LIMIT_MIN)
        test_case.assertLessEqual(parallel_limit, CHANNEL_PARALLEL_LIMIT_MAX)
    if "assignmentLimit" in payload:
        assignment_limit = payload["assignmentLimit"]
        test_case.assertIsInstance(assignment_limit, int)
        test_case.assertNotIsInstance(assignment_limit, bool)
        test_case.assertGreaterEqual(assignment_limit, CHANNEL_ASSIGNMENT_LIMIT_MIN)
        test_case.assertLessEqual(assignment_limit, CHANNEL_ASSIGNMENT_LIMIT_MAX)
    test_case.assertIsInstance(payload.get("archived"), bool)
    revision = payload.get("revision")
    test_case.assertIsInstance(revision, int)
    test_case.assertNotIsInstance(revision, bool)
    test_case.assertGreaterEqual(revision, 0)
    created_at = payload.get("createdAt")
    test_case.assertIsInstance(created_at, str)
    test_case.assertTrue(bool(created_at))


def assert_valid_openbot_db_records(test_case: unittest.TestCase, db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        for agent_id, thread_id, agent_json in conn.execute(
            "SELECT agent_id, thread_id, agent_json FROM projection_agents"
        ).fetchall():
            payload = json.loads(agent_json)
            _assert_valid_agent_record(
                test_case,
                payload,
                expected_id=str(agent_id),
                expected_thread_id=thread_id,
                check_thread_id_match=True,
            )
        for (event_payload,) in conn.execute(
            "SELECT payload_json FROM orchestration_events WHERE aggregate_type = 'agents' AND event_type = 'agents.replaced'"
        ).fetchall():
            roster = json.loads(event_payload)
            for item in roster["agents"]:
                _assert_valid_agent_record(test_case, item)
        for channel_id, channel_json in conn.execute(
            "SELECT channel_id, channel_json FROM projection_channels"
        ).fetchall():
            _assert_valid_channel_record(
                test_case,
                json.loads(channel_json),
                expected_id=str(channel_id),
            )
        for (event_payload,) in conn.execute(
            "SELECT payload_json FROM orchestration_events WHERE aggregate_type = 'channel' AND event_type = 'channel.changed'"
        ).fetchall():
            ch_event = json.loads(event_payload)
            _assert_valid_channel_record(test_case, ch_event["channel"])
    finally:
        conn.close()


class ApplyTests(unittest.TestCase):
    def _run_cli(
        self,
        args: list[str],
        cwd: Path,
        *,
        stdin_text: str | None = None,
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
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_interactive_approval_cancel_and_accept(self) -> None:
        password = "apply-approve-pw"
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

            meta_a = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_a.read_text(encoding="utf-8"))
            agent_a["title"] = "Updated Title A"
            meta_a.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")
            db_before = (data_dir / OPENBOT_DB_FILENAME).read_bytes()

            for reply in ("no\n", ""):
                res_cancel = self._run_cli(
                    ["apply", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                    cwd=root,
                    stdin_text=reply,
                )
                self.assertEqual(res_cancel.returncode, 1)
                self.assertIn("cancelled", res_cancel.stderr)
                self.assertEqual((data_dir / OPENBOT_DB_FILENAME).read_bytes(), db_before)

            res_yes = self._run_cli(
                ["apply", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
                stdin_text="yes\n",
            )
            self.assertEqual(res_yes.returncode, 0, res_yes.stderr)
            self.assertIn("Apply complete! Resources: 0 added, 1 changed, 0 destroyed.", res_yes.stdout)

            plan_after = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan_after.operations, ())

    def test_running_openbot_guard_and_stale_marker(self) -> None:
        password = "apply-marker-pw"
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
            meta_a = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_a.read_text(encoding="utf-8"))
            agent_a["title"] = "Edited Title"
            meta_a.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

            marker_path = data_dir / RUN_MARKER_FILENAME
            now_ms = int(time.time() * 1000)
            marker_path.write_text(
                json.dumps({"version": 1, "state": "running", "heartbeatAt": now_ms}),
                encoding="utf-8",
            )
            with self.assertRaises(ApplyError) as running_ctx:
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents-ws",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertIn("running", str(running_ctx.exception))

            with self.assertRaises(ApplyError) as linux_ctx:
                check_openbot_not_running(data_dir, now_ms=now_ms, platform="linux")
            linux_msg = str(linux_ctx.exception)
            self.assertIn(
                "Stop OpenBot on Linux first:\n  sudo openbot stop && sudo systemctl stop openbot",
                linux_msg,
            )
            self.assertNotIn("systemctl --user", linux_msg)
            self.assertNotIn("pkill", linux_msg)

            with self.assertRaises(ApplyError) as darwin_ctx:
                check_openbot_not_running(data_dir, now_ms=now_ms, platform="darwin")
            self.assertNotIn("systemctl", str(darwin_ctx.exception))

            marker_path.write_text(
                json.dumps({"version": 1, "state": "running", "heartbeatAt": now_ms - 300_000}),
                encoding="utf-8",
            )
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            agent_a["title"] = "Edited Title 2"
            meta_a.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")
            marker_path.write_text(
                json.dumps({"version": 1, "state": "clean", "heartbeatAt": now_ms}),
                encoding="utf-8",
            )
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

    def test_drift_detection_aborts_before_mutation(self) -> None:
        password = "apply-drift-pw"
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

            meta_a = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_a.read_text(encoding="utf-8"))
            agent_a["title"] = "Before Approval"
            meta_a.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

            drifted_agent = copy.deepcopy(agent_a)
            drifted_agent["title"] = "Changed Mid Prompt"
            db_before = (data_dir / OPENBOT_DB_FILENAME).read_bytes()

            with self.assertRaises(ApplyError) as drift_ctx:
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=False,
                    agents_root=root / "agents-ws",
                    input_stream=_MutatingApproveStream(
                        meta_a,
                        json.dumps(drifted_agent, indent=2) + "\n",
                    ),
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertIn("changed after plan approval", str(drift_ctx.exception))
            self.assertEqual((data_dir / OPENBOT_DB_FILENAME).read_bytes(), db_before)

    def test_full_e2e_roundtrip_macos_v10_and_linux_obk1(self) -> None:
        for mode in ("v10", "obk1"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                data_dir = root / f"openbot-{mode}"
                data_dir.mkdir()
                password: str | None = None
                if mode == "v10":
                    password = "e2e-apply-v10-password"
                    _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
                    key_args = ["--vault-key", password]
                else:
                    file_key = os.urandom(32)
                    (data_dir / SECRET_STORAGE_KEY_FILENAME).write_text(
                        base64.b64encode(file_key).decode("ascii") + "\n",
                        encoding="utf-8",
                    )
                    _seed_full_openbot_dir(data_dir, lambda s: encrypt_obk1_base64(s, file_key))
                    key_args = []

                cfg_dir = root / "repo-cfg"
                cfg_dir.mkdir()
                exp = self._run_cli(
                    ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), *key_args],
                    cwd=root,
                )
                self.assertEqual(exp.returncode, 0, exp.stderr)

                meta_a = cfg_dir / "agents" / "agent-a" / "metadata.json"
                agent_a = json.loads(meta_a.read_text(encoding="utf-8"))
                agent_a["name"] = "Renamed Agent"
                agent_a["routines"][0]["instruction"] = "Updated daily instruction"
                agent_a["preferences"]["apiKeyNames"] = ["AGENT_A_KEY"]
                meta_a.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")
                (cfg_dir / "agents" / "agent-a" / "AGENTS.md").write_text(
                    "# Updated Agent A Instructions\n",
                    encoding="utf-8",
                )

                meta_b_dir = cfg_dir / "agents" / "agent-b"
                new_agent = json.loads((meta_b_dir / "metadata.json").read_text(encoding="utf-8"))
                shutil.rmtree(meta_b_dir)
                new_agent["name"] = "New Analyst"
                new_agent["preferences"]["apiKeyNames"] = ["NEW_KEY"]
                new_dir = cfg_dir / "agents" / "new-analyst"
                new_dir.mkdir(parents=True)
                (new_dir / "metadata.json").write_text(json.dumps(new_agent, indent=2) + "\n", encoding="utf-8")

                channels = json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))
                channels[0]["members"] = ["agent-a", "new-analyst"]
                channels[0]["lead"] = "agent-a"
                channels.append(
                    {
                        "key": "CH_TWO",
                        "name": "releases",
                        "title": "Release Ops",
                        "instructions": "Ship safely",
                        "members": ["new-analyst", "agent-a"],
                        "lead": "new-analyst",
                        "image": None,
                        "archived": False,
                        "routines": [],
                    }
                )
                (cfg_dir / "channels.json").write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

                mcp = json.loads((cfg_dir / "mcp.json").read_text(encoding="utf-8"))
                mcp[0]["enabled"] = False
                mcp.append(
                    {
                        "id": "",
                        "name": "second-mcp",
                        "transport": "http",
                        "enabled": True,
                        "command": "",
                        "args": [],
                        "env": [],
                        "envPassthrough": [],
                        "workingDirectory": "",
                        "url": "http://127.0.0.1:9999/mcp",
                        "headers": [{"key": "Authorization", "value": "Bearer xyz"}],
                    }
                )
                (cfg_dir / "mcp.json").write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")

                workflows = json.loads((cfg_dir / "workflows.json").read_text(encoding="utf-8"))
                workflows[0]["graph"]["nodes"][1]["fields"] = {
                    "agentId": "new-analyst",
                    "channelId": "CH_TWO",
                }
                (cfg_dir / "workflows.json").write_text(json.dumps(workflows, indent=2) + "\n", encoding="utf-8")

                settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
                settings["customProviders"][0]["apiKey"] = "rotated-provider-key"
                settings["customAgents"] = [
                    {
                        "id": "ca-1",
                        "name": "Runner",
                        "command": "runner",
                        "args": ["--fast"],
                        "envNames": ["RUNNER_TOKEN"],
                        "env": {"RUNNER_TOKEN": "runner-secret"},
                    }
                ]
                settings["sidebarSections"] = [{"name": "Core", "agentKeys": ["agent-a", "new-analyst"]}]
                settings["routineFlows"][0]["toAgentKey"] = "new-analyst"
                settings["routineFlowPositions"] = [
                    {"agentKey": "agent-a", "nodeKey": "agent:new-analyst", "x": 150.0, "y": 260.0}
                ]
                (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

                server = json.loads((cfg_dir / "server.json").read_text(encoding="utf-8"))
                server["promptCacheTtl"] = "1h"
                server["memoryLimit"] = {"limit": 1024}
                server["skillLimit"] = {"limit": 256}
                server["ownerNotificationLevel"] = "all"
                (cfg_dir / "server.json").write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")

                vault = json.loads((cfg_dir / "vault.json").read_text(encoding="utf-8"))
                vault["api_keys"]["SHARED_API_KEY"] = "rotated-shared-secret"
                vault["api_keys"]["NEW_KEY"] = "new-analyst-secret"
                (cfg_dir / "vault.json").write_text(json.dumps(vault, indent=2) + "\n", encoding="utf-8")

                apply_flag = "--auto-approve" if mode == "v10" else "-auto-approve"
                res_apply = self._run_cli(
                    ["apply", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), *key_args, apply_flag],
                    cwd=root,
                    env_extra={"HOME": str(root / "fake-home")},
                )
                self.assertEqual(res_apply.returncode, 0, res_apply.stderr)
                self.assertIn("Apply complete!", res_apply.stdout)

                res_plan = self._run_cli(
                    ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), *key_args],
                    cwd=root,
                )
                self.assertEqual(res_plan.returncode, 0, res_plan.stderr)
                self.assertEqual(res_plan.stdout, "No changes.\n")

                bindings = load_bindings(cfg_dir, data_dir)
                agent_bindings = {b.key: b.remote_id for b in bindings if b.resource_type == "agent"}
                self.assertEqual(agent_bindings["agent-a"], "agent-a")
                self.assertIn("new-analyst", agent_bindings)
                self.assertNotIn("agent-b", agent_bindings)
                self.assertEqual(
                    (data_dir / "workspaces" / "agent-a" / "AGENTS.md").read_text(encoding="utf-8"),
                    "# Updated Agent A Instructions\n",
                )
                skill_limit_disk = json.loads(
                    (data_dir / SERVER_PREFERENCE_FILES["skillLimit"]).read_text(encoding="utf-8")
                )
                self.assertEqual(skill_limit_disk, {"version": 1, "limit": 256})

                conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
                events = conn.execute(
                    "SELECT event_type, payload_json FROM orchestration_events WHERE aggregate_type = 'agents' ORDER BY sequence"
                ).fetchall()
                conn.close()
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0][0], "agents.replaced")
                roster_ids = [item["id"] for item in json.loads(events[0][1])["agents"]]
                self.assertEqual(roster_ids, ["agent-a", agent_bindings["new-analyst"]])
                assert_valid_openbot_db_records(self, data_dir / OPENBOT_DB_FILENAME)

                vault_after = read_vault_record(
                    data_dir,
                    SafeStorageResolver(password, data_dir=data_dir),
                )
                vault_agents_by_name = {
                    item["name"]: item.get("agents")
                    for item in vault_after["apiKeys"]
                }
                self.assertEqual(
                    vault_agents_by_name,
                    {
                        "AGENT_A_KEY": ["agent-a"],
                        "NEW_KEY": [agent_bindings["new-analyst"]],
                        "SHARED_API_KEY": [],
                    },
                )
                for item in vault_after["apiKeys"]:
                    self.assertIn("agents", item)

    def test_fresh_empty_v73_db_apply_then_plan_then_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-fresh"
            data_dir.mkdir()
            file_key = os.urandom(32)
            (data_dir / SECRET_STORAGE_KEY_FILENAME).write_text(
                base64.b64encode(file_key).decode("ascii") + "\n",
                encoding="utf-8",
            )
            create_empty_v73_db(data_dir / OPENBOT_DB_FILENAME)

            cfg_dir = root / "repo-cfg"
            sample_dir = cfg_dir / "agents" / "sample-agent"
            sample_dir.mkdir(parents=True)
            (sample_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "name": "Sample Agent",
                        "title": "Assistant",
                        "description": "General helper",
                        "avatarSeed": "seed-sample",
                        "avatarHue": 30,
                        "avatar": None,
                        "provider": "pi",
                        "model": "local/gpt-test",
                        "reasoningEffort": "high",
                        "notifications": True,
                        "skills": [],
                        "mcpServers": ["tools-mcp"],
                        "files": None,
                        "routines": [
                            {
                                "key": "r-1",
                                "name": "Daily",
                                "instruction": "Check",
                                "active": True,
                                "timezone": "UTC",
                                "schedule": {"kind": "daily", "time": "09:00"},
                                "limitPolicy": "wait",
                                "missedPolicy": "skip",
                                "runIn": "thread",
                            }
                        ],
                        "preferences": {
                            "access": "full",
                            "autoApprove": True,
                            "apiKeyNames": ["AGENT_TOKEN"],
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (sample_dir / "AGENTS.md").write_text("# Sample Instructions\nBe thorough.\n", encoding="utf-8")
            (cfg_dir / "channels.json").write_text(
                json.dumps(
                    [
                        {
                            "key": "GENERAL",
                            "name": "general",
                            "title": "",
                            "instructions": "",
                            "members": ["sample-agent"],
                            "lead": "sample-agent",
                            "image": None,
                            "archived": False,
                            "routines": [],
                        }
                    ],
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "mcp.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "",
                            "name": "tools-mcp",
                            "transport": "stdio",
                            "enabled": True,
                            "command": "uvx",
                            "args": ["tools-mcp"],
                            "env": [],
                            "envPassthrough": [],
                            "workingDirectory": "",
                            "url": "",
                            "headers": [],
                            "allowAllAgents": False,
                        }
                    ],
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "workflows.json").write_text(
                json.dumps(
                    [
                        {
                            "title": "Sample Flow",
                            "graph": {
                                "nodes": [
                                    {
                                        "id": "n-trig",
                                        "kind": "trigger",
                                        "at": {"x": 10.0, "y": 10.0},
                                        "fields": {"trigger": "manual"},
                                    },
                                    {
                                        "id": "n-ag",
                                        "kind": "agent",
                                        "at": {"x": 200.0, "y": 10.0},
                                        "fields": {"agentId": "sample-agent"},
                                    },
                                ],
                                "edges": [
                                    {"id": "e-1", "from": "n-trig", "to": "n-ag", "type": "text"}
                                ],
                                "strokes": [],
                            },
                            "format": 1,
                        }
                    ],
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "customProviders": [],
                        "customAgents": [],
                        "sidebarSections": [],
                        "routineFlows": [],
                        "cleared": [],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "server.json").write_text(
                json.dumps(copy.deepcopy(DEFAULT_SERVER_PREFERENCES), indent=2) + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "vault.json").write_text(
                json.dumps(
                    {
                        "logins": [],
                        "cards": [],
                        "contact_info": [],
                        "api_keys": {"AGENT_TOKEN": "secret-val"},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            agents_ws = root / "agents-ws"
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                auto_approve=True,
                agents_root=agents_ws,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir).operations,
                (),
            )
            assert_valid_openbot_db_records(self, data_dir / OPENBOT_DB_FILENAME)
            self.assertTrue(binding_path(cfg_dir).is_file())
            access_path = data_dir / MCP_ACCESS_FILENAME
            self.assertTrue(access_path.is_file())
            self.assertEqual(stat.S_IMODE(access_path.stat().st_mode), 0o600)
            access_payload = json.loads(access_path.read_text(encoding="utf-8"))
            plan_after = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir)
            applied_agent_id = dict(plan_after.agent_ids)["sample-agent"]
            applied_mcp_id = dict(plan_after.mcp_ids)["tools-mcp"]
            self.assertEqual(
                access_payload,
                {
                    "version": 1,
                    "revision": 1,
                    "servers": {
                        applied_mcp_id: {
                            "agents": [applied_agent_id],
                            "everyone": "use",
                            "roles": {},
                        }
                    },
                },
            )
            exp = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir)],
                cwd=root,
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)
            self.assertIn("(already current)", exp.stdout)

    def test_zero_diff_adoption_writes_bindings_without_mutating_db(self) -> None:
        password = "apply-adopt-pw"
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

            binding_path(cfg_dir).unlink()
            db_before = (data_dir / OPENBOT_DB_FILENAME).read_bytes()

            res = self._run_cli(
                ["apply", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("No changes.", res.stdout)
            self.assertEqual((data_dir / OPENBOT_DB_FILENAME).read_bytes(), db_before)
            self.assertTrue(binding_path(cfg_dir).is_file())

    def test_randomized_apply_plan_convergence_and_bijective_bindings(self) -> None:
        rng = random.Random(2026)
        password = "prop-vault-password"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-prop"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )

            for step in range(20):
                agents_root = cfg_dir / "agents"
                meta_a = agents_root / "agent-a" / "metadata.json"
                agent_a = json.loads(meta_a.read_text(encoding="utf-8"))
                agent_a["name"] = f"Agent A Step {step}"
                agent_a["preferences"]["autoApprove"] = bool(step % 2 == 0)
                meta_a.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

                instr_choice = step % 3
                instr_file_a = agents_root / "agent-a" / "AGENTS.md"
                expected_instr_a: str | None = None
                if instr_choice == 0:
                    expected_instr_a = f"Instructions step {step}\n"
                    instr_file_a.write_text(expected_instr_a, encoding="utf-8")
                elif instr_file_a.exists():
                    instr_file_a.unlink()

                extra_dir = agents_root / "extra-bot"
                if not extra_dir.exists():
                    extra = copy.deepcopy(agent_a)
                    extra["name"] = "Extra Bot"
                    extra["routines"] = []
                    extra["preferences"] = {"autoApprove": True}
                    extra_dir.mkdir(parents=True)
                    (extra_dir / "metadata.json").write_text(json.dumps(extra, indent=2) + "\n", encoding="utf-8")
                elif rng.random() < 0.5:
                    extra_meta = json.loads((extra_dir / "metadata.json").read_text(encoding="utf-8"))
                    extra_meta["name"] = f"Extra Bot {step}"
                    (extra_dir / "metadata.json").write_text(json.dumps(extra_meta, indent=2) + "\n", encoding="utf-8")

                agent_slugs = sorted(p.name for p in agents_root.iterdir() if p.is_dir())
                channels = json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))
                mcp = json.loads((cfg_dir / "mcp.json").read_text(encoding="utf-8"))
                vault = json.loads((cfg_dir / "vault.json").read_text(encoding="utf-8"))

                if rng.random() < 0.5 and "agent-b" in agent_slugs:
                    channels[0]["members"] = ["agent-a", "agent-b"]
                else:
                    channels[0]["members"] = ["agent-a"]
                channels[0]["lead"] = "agent-a"

                mcp[0]["enabled"] = bool(step % 3 != 0)
                vault["api_keys"]["SHARED_API_KEY"] = f"rot-{step}-{rng.randint(100, 999)}"

                (cfg_dir / "channels.json").write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
                (cfg_dir / "mcp.json").write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")
                (cfg_dir / "vault.json").write_text(json.dumps(vault, indent=2) + "\n", encoding="utf-8")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents-ws",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post.operations, (), f"step={step}: {post.operations}")
                self.assertEqual(post.local_fingerprint, post.remote_fingerprint)

                bindings = load_bindings(cfg_dir, data_dir)
                ids = [b.remote_id for b in bindings]
                self.assertEqual(len(ids), len(set(ids)))
                bound_agents = {b.key: b.remote_id for b in bindings if b.resource_type == "agent"}
                self.assertEqual(set(bound_agents.keys()), set(agent_slugs))
                self.assertEqual(bound_agents["agent-a"], "agent-a")
                ws_instr = data_dir / "workspaces" / "agent-a" / "AGENTS.md"
                if expected_instr_a is None:
                    self.assertFalse(ws_instr.exists())
                else:
                    self.assertEqual(ws_instr.read_text(encoding="utf-8"), expected_instr_a)
                assert_valid_openbot_db_records(self, data_dir / OPENBOT_DB_FILENAME)

    def test_recreate_agent_deleted_out_of_band_and_preserve_empty_channel(self) -> None:
        password = "apply-recreate-pw"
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
            conn.execute("DELETE FROM projection_agents WHERE agent_id = 'agent-a'")
            ch_json_raw = conn.execute(
                "SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'"
            ).fetchone()[0]
            ch_json = json.loads(ch_json_raw)
            ch_json["members"] = []
            ch_json["leadAgentId"] = None
            conn.execute(
                "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                (json.dumps(ch_json),),
            )
            conn.commit()
            conn.close()

            p1 = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            agent_ops = [op for op in p1.operations if op.resource_type == "agent"]
            channel_ops = [op for op in p1.operations if op.resource_type == "channel"]
            self.assertEqual([(op.action, op.key, op.remote_id) for op in agent_ops], [("create", "agent-a", None)])
            self.assertEqual([(op.action, op.key, op.remote_id) for op in channel_ops], [("update", "ch-1", "ch-1")])

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(post.operations, ())
            self.assertEqual(post.local_fingerprint, post.remote_fingerprint)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            channel_rows = conn.execute(
                "SELECT channel_id, channel_json FROM projection_channels"
            ).fetchall()
            agent_rows = conn.execute(
                "SELECT agent_id, json_extract(agent_json, '$.name') FROM projection_agents"
            ).fetchall()
            conn.close()
            self.assertEqual([r[0] for r in channel_rows], ["ch-1"])

            bindings = load_bindings(cfg_dir, data_dir)
            bound_agents = {b.key: b.remote_id for b in bindings if b.resource_type == "agent"}
            bound_channels = {b.key: b.remote_id for b in bindings if b.resource_type == "channel"}
            self.assertNotEqual(bound_agents["agent-a"], "agent-a")
            self.assertEqual(bound_agents["agent-b"], "agent-b")
            self.assertEqual(bound_channels["ch-1"], "ch-1")
            db_agents_by_name = {name: aid for aid, name in agent_rows}
            self.assertEqual(db_agents_by_name["Agent A"], bound_agents["agent-a"])
            ch_after = json.loads(channel_rows[0][1])
            self.assertEqual(ch_after["members"], [{"agentId": bound_agents["agent-a"]}])
            self.assertEqual(ch_after["leadAgentId"], bound_agents["agent-a"])
            assert_valid_openbot_db_records(self, data_dir / OPENBOT_DB_FILENAME)

    def test_repairs_incomplete_stored_agent_and_channel_records(self) -> None:
        password = "apply-repair-pw"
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
            agent_a = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'").fetchone()[0]
            )
            for field in ("threadId", "preview", "avatarUrl"):
                agent_a.pop(field, None)
            conn.execute(
                "UPDATE projection_agents SET agent_json = ? WHERE agent_id = 'agent-a'",
                (json.dumps(agent_a),),
            )
            ch_1 = json.loads(
                conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
            )
            for field in ("revision", "createdAt"):
                ch_1.pop(field, None)
            conn.execute(
                "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                (json.dumps(ch_1),),
            )
            conn.commit()
            conn.close()

            repair_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            by_key = {(op.resource_type, op.key): op for op in repair_plan.operations}
            self.assertIn(("agent", "agent-a"), by_key)
            self.assertEqual(
                [c.field for c in by_key[("agent", "agent-a")].changes],
                ["storedProfile"],
            )
            self.assertIn(("channel", "ch-1"), by_key)
            self.assertEqual(
                [c.field for c in by_key[("channel", "ch-1")].changes],
                ["storedChannel"],
            )

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            assert_valid_openbot_db_records(self, data_dir / OPENBOT_DB_FILENAME)
            post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(post.operations, ())
            self.assertEqual(post.local_fingerprint, post.remote_fingerprint)

    def test_instructions_lifecycle_and_validation(self) -> None:
        password = "apply-instr-pw"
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

            local_instr = cfg_dir / "agents" / "agent-a" / "AGENTS.md"
            ws_a = data_dir / "workspaces" / "agent-a"
            ws_instr = ws_a / "AGENTS.md"
            ws_claude = ws_a / "CLAUDE.md"
            ws_claude.write_text("# Old Claude rules\n", encoding="utf-8")

            local_instr.write_text("# Agent A Rules\nFirst line", encoding="utf-8")
            p_add = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual([c.field for c in p_add.operations[0].changes], ["instructions"])
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertEqual(ws_instr.read_text(encoding="utf-8"), "# Agent A Rules\nFirst line")
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            local_instr.unlink()
            p_del = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual([c.field for c in p_del.operations[0].changes], ["instructions"])
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertFalse(ws_instr.exists())
            self.assertFalse(ws_claude.exists())
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            local_instr.write_text("# Restored Rules\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("DELETE FROM projection_agents WHERE agent_id = 'agent-a'")
            conn.commit()
            conn.close()
            agents_ws = root / "agents-ws-recreate"
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=agents_ws,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            new_aid = dict(load_bindings(cfg_dir, data_dir) and {
                b.key: b.remote_id for b in load_bindings(cfg_dir, data_dir) if b.resource_type == "agent"
            })["agent-a"]
            self.assertEqual(
                (agents_ws / new_aid / "AGENTS.md").read_text(encoding="utf-8"),
                "# Restored Rules\n",
            )

            extra = cfg_dir / "agents" / "agent-a" / "notes.txt"
            extra.write_text("bad", encoding="utf-8")
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            extra.unlink()

            local_instr.write_text("x" * (MAX_AGENT_INSTRUCTIONS_CHARS + 1), encoding="utf-8")
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            local_instr.unlink()
            outside = root / "outside.md"
            outside.write_text("outside", encoding="utf-8")
            local_instr.symlink_to(outside)
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            local_instr.unlink()

            ws_loop = agents_ws / new_aid / "AGENTS.md"
            ws_loop.unlink()
            ws_loop.symlink_to(ws_loop)
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            ws_loop.unlink()

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_with_key = {"key": "agent-a", **meta_a}
            meta_a_path.write_text(json.dumps(meta_with_key, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            for bad_slug in ("QA_TESTER", "bad--slug", "bad.slug"):
                bad_dir = cfg_dir / "agents" / bad_slug
                bad_dir.mkdir()
                (bad_dir / "metadata.json").write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError):
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                shutil.rmtree(bad_dir)

            (cfg_dir / "agents.json").write_text("[]\n", encoding="utf-8")
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

    def _assert_valid_openbot_mcp_access_file(self, data_dir: Path) -> dict[str, Any]:
        access_path = data_dir / MCP_ACCESS_FILENAME
        self.assertTrue(access_path.is_file())
        self.assertEqual(stat.S_IMODE(access_path.stat().st_mode), 0o600)
        parsed = json.loads(access_path.read_text(encoding="utf-8"))
        self.assertIsInstance(parsed, dict)
        self.assertTrue(set(parsed.keys()).issubset({"version", "revision", "servers", "memberServersLimited"}))
        self.assertEqual(parsed.get("version"), 1)
        self.assertNotIsInstance(parsed.get("version"), bool)
        revision = parsed.get("revision")
        self.assertIsInstance(revision, int)
        self.assertNotIsInstance(revision, bool)
        self.assertGreaterEqual(revision, 0)
        if "memberServersLimited" in parsed:
            self.assertIs(parsed["memberServersLimited"], True)
        servers = parsed.get("servers")
        self.assertIsInstance(servers, dict)
        self.assertLessEqual(len(servers), 1000)
        for sid, entry in servers.items():
            self.assertIsInstance(sid, str)
            self.assertTrue(sid)
            self.assertIsInstance(entry, dict)
            self.assertEqual(set(entry.keys()), {"agents", "everyone", "roles"})
            self.assertIn(entry["everyone"], MCP_ACCESS_LEVELS)
            roles = entry["roles"]
            self.assertIsInstance(roles, dict)
            self.assertLessEqual(len(roles), 100)
            for rid, level in roles.items():
                self.assertIsInstance(rid, str)
                self.assertTrue(rid)
                self.assertIn(level, MCP_ACCESS_LEVELS)
            agents = entry["agents"]
            if agents is not None:
                self.assertIsInstance(agents, list)
                self.assertLessEqual(len(agents), 1000)
                self.assertEqual(len(agents), len(set(agents)))
                for aid in agents:
                    self.assertIsInstance(aid, str)
                    self.assertTrue(aid)
        return parsed

    def test_mcp_access_lifecycle_defaults_preservation_and_cleanup(self) -> None:
        password = "mcp-access-lifecycle-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            mcp_path = cfg_dir / "mcp.json"
            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_b_path = cfg_dir / "agents" / "agent-b" / "metadata.json"
            access_path = data_dir / MCP_ACCESS_FILENAME

            self.assertFalse(access_path.exists())
            mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
            self.assertTrue(mcp[0]["allowAllAgents"])
            self.assertEqual(json.loads(meta_a_path.read_text(encoding="utf-8"))["mcpServers"], [])
            self.assertEqual(json.loads(meta_b_path.read_text(encoding="utf-8"))["mcpServers"], [])

            mcp[0]["allowAllAgents"] = False
            mcp_path.write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            payload1 = self._assert_valid_openbot_mcp_access_file(data_dir)
            self.assertEqual(payload1["revision"], 1)
            self.assertEqual(
                payload1["servers"],
                {"mcp-1": {"agents": [], "everyone": "use", "roles": {}}},
            )

            settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
            settings["sidebarSections"] = [{"name": "Updated", "agentKeys": ["agent-a", "agent-b"]}]
            (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertEqual(json.loads(access_path.read_text(encoding="utf-8"))["revision"], 1)

            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_b = json.loads(meta_b_path.read_text(encoding="utf-8"))
            meta_a["mcpServers"] = ["custom-mcp"]
            meta_b["mcpServers"] = ["custom-mcp", "disabled-mcp"]
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
            meta_b_path.write_text(json.dumps(meta_b, indent=2) + "\n", encoding="utf-8")
            mcp.append(
                {
                    "id": "",
                    "name": "disabled-mcp",
                    "transport": "stdio",
                    "enabled": False,
                    "command": "disabled-mcp",
                    "args": [],
                    "env": [],
                    "envPassthrough": [],
                    "workingDirectory": "",
                    "url": "",
                    "headers": [],
                    "allowAllAgents": False,
                }
            )
            mcp_path.write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")

            access_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "revision": 5,
                        "servers": {
                            "mcp-1": {
                                "agents": ["agent-a", "agent-stale"],
                                "everyone": "manage",
                                "roles": {"role-admin": "manage"},
                            },
                            "mcp-stale": {"agents": [], "everyone": "none", "roles": {}},
                        },
                        "memberServersLimited": True,
                    }
                ),
                encoding="utf-8",
            )

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            payload2 = self._assert_valid_openbot_mcp_access_file(data_dir)
            self.assertEqual(payload2["revision"], 6)
            self.assertTrue(payload2["memberServersLimited"])
            self.assertNotIn("mcp-stale", payload2["servers"])
            mcp_ids = dict(plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).mcp_ids)
            disabled_id = mcp_ids["disabled-mcp"]
            self.assertEqual(
                payload2["servers"]["mcp-1"],
                {
                    "agents": ["agent-a", "agent-b"],
                    "everyone": "manage",
                    "roles": {"role-admin": "manage"},
                },
            )
            self.assertEqual(
                payload2["servers"][disabled_id],
                {"agents": ["agent-b"], "everyone": "use", "roles": {}},
            )

            mcp[0]["allowAllAgents"] = True
            mcp.pop()
            mcp_path.write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")
            meta_a["mcpServers"] = []
            meta_b["mcpServers"] = []
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
            meta_b_path.write_text(json.dumps(meta_b, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            payload3 = self._assert_valid_openbot_mcp_access_file(data_dir)
            self.assertEqual(payload3["revision"], 7)
            self.assertEqual(
                payload3["servers"],
                {"mcp-1": {"agents": None, "everyone": "manage", "roles": {"role-admin": "manage"}}},
            )

            access_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "revision": 7,
                        "servers": {"mcp-1": {"agents": None, "everyone": "use", "roles": {}}},
                    }
                ),
                encoding="utf-8",
            )
            mcp[0]["allowAllAgents"] = False
            mcp_path.write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")
            shutil.rmtree(cfg_dir / "agents" / "agent-a")
            shutil.rmtree(cfg_dir / "agents" / "agent-b")
            (cfg_dir / "channels.json").write_text("[]\n", encoding="utf-8")
            (cfg_dir / "workflows.json").write_text("[]\n", encoding="utf-8")
            settings["sidebarSections"] = []
            settings["routineFlows"] = []
            settings["routineFlowPositions"] = []
            (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            (cfg_dir / "vault.json").write_text(
                json.dumps({"logins": [], "cards": [], "contact_info": [], "api_keys": {}}, indent=2) + "\n",
                encoding="utf-8",
            )
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            payload4 = self._assert_valid_openbot_mcp_access_file(data_dir)
            self.assertEqual(
                payload4["servers"],
                {"mcp-1": {"agents": [], "everyone": "use", "roles": {}}},
            )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

    def test_mcp_access_property_roundtrip_and_openbot_contract(self) -> None:
        rng = random.Random(20261206)
        password = "mcp-prop-vault-password"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-prop-mcp"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            base_agent = json.loads((cfg_dir / "agents" / "agent-b" / "metadata.json").read_text(encoding="utf-8"))
            (cfg_dir / "channels.json").write_text("[]\n", encoding="utf-8")
            (cfg_dir / "workflows.json").write_text("[]\n", encoding="utf-8")
            settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
            settings["sidebarSections"] = []
            settings["routineFlows"] = []
            settings["routineFlowPositions"] = []
            (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            (cfg_dir / "vault.json").write_text(
                json.dumps({"logins": [], "cards": [], "contact_info": [], "api_keys": {}}, indent=2) + "\n",
                encoding="utf-8",
            )

            all_agent_keys = ["alpha", "beta", "gamma", "delta"]
            all_mcp_names = ["mcp-alpha", "mcp-beta", "mcp-gamma", "mcp-delta"]

            for step in range(32):
                agents_root = cfg_dir / "agents"
                for existing_dir in list(agents_root.iterdir()):
                    if existing_dir.is_dir():
                        shutil.rmtree(existing_dir)

                n_agents = rng.randint(0, 4)
                active_agents = sorted(rng.sample(all_agent_keys, n_agents))
                n_mcps = rng.randint(0, 4)
                active_mcps = sorted(rng.sample(all_mcp_names, n_mcps))

                mcp_entries: list[dict[str, Any]] = []
                allow_all_map: dict[str, bool] = {}
                for m_name in active_mcps:
                    allow_all = rng.choice([True, False])
                    allow_all_map[m_name] = allow_all
                    mcp_entries.append(
                        {
                            "id": "",
                            "name": m_name,
                            "transport": "stdio",
                            "enabled": rng.choice([True, False]),
                            "command": m_name,
                            "args": [],
                            "env": [],
                            "envPassthrough": [],
                            "workingDirectory": "",
                            "url": "",
                            "headers": [],
                            "allowAllAgents": allow_all,
                        }
                    )

                expected_agent_mcps: dict[str, list[str]] = {}
                for a_key in active_agents:
                    assigned = sorted(
                        m_name
                        for m_name in active_mcps
                        if not allow_all_map[m_name] and rng.random() < 0.5
                    )
                    agent_name = f"Agent {a_key} {step}"
                    expected_agent_mcps[agent_name] = assigned
                    agent_meta = copy.deepcopy(base_agent)
                    agent_meta["name"] = agent_name
                    agent_meta["routines"] = []
                    agent_meta["preferences"] = {"autoApprove": True}
                    agent_meta["mcpServers"] = assigned
                    a_dir = agents_root / a_key
                    a_dir.mkdir(parents=True, exist_ok=True)
                    (a_dir / "metadata.json").write_text(json.dumps(agent_meta, indent=2) + "\n", encoding="utf-8")

                (cfg_dir / "mcp.json").write_text(json.dumps(mcp_entries, indent=2) + "\n", encoding="utf-8")

                if step % 4 == 0 and (data_dir / MCP_ACCESS_FILENAME).is_file():
                    raw_access = json.loads((data_dir / MCP_ACCESS_FILENAME).read_text(encoding="utf-8"))
                    raw_access["memberServersLimited"] = rng.choice([True, False])
                    if not raw_access["memberServersLimited"]:
                        raw_access.pop("memberServersLimited", None)
                    raw_access["servers"]["stale-server"] = {"agents": ["stale-agent"], "everyone": "none", "roles": {"r1": "use"}}
                    (data_dir / MCP_ACCESS_FILENAME).write_text(json.dumps(raw_access), encoding="utf-8")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents-ws",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                if (data_dir / MCP_ACCESS_FILENAME).exists():
                    access_doc = self._assert_valid_openbot_mcp_access_file(data_dir)
                    self.assertNotIn("stale-server", access_doc["servers"])
                    for entry in access_doc["servers"].values():
                        if entry["agents"] is not None:
                            self.assertNotIn("stale-agent", entry["agents"])

                post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post.operations, (), f"step={step}: {post.operations}")
                self.assertEqual(post.local_fingerprint, post.remote_fingerprint)

                roundtrip_dir = root / f"roundtrip-{step}"
                roundtrip_dir.mkdir()
                export_openbot(output_dir=roundtrip_dir, openbot_data_dir=data_dir, vault_key=password)
                rt_mcp = json.loads((roundtrip_dir / "mcp.json").read_text(encoding="utf-8"))
                self.assertEqual(
                    [(m["name"], m["allowAllAgents"]) for m in rt_mcp],
                    [(m["name"], m["allowAllAgents"]) for m in mcp_entries],
                )
                rt_agent_mcps: dict[str, list[str]] = {}
                for p in (roundtrip_dir / "agents").iterdir():
                    if p.is_dir():
                        meta = json.loads((p / "metadata.json").read_text(encoding="utf-8"))
                        rt_agent_mcps[meta["name"]] = meta["mcpServers"]
                self.assertEqual(rt_agent_mcps, expected_agent_mcps)

    def test_vault_api_keys_always_explicitly_scoped_and_repairs_unscoped(self) -> None:
        password = "vault-scope-repair-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            storage = SafeStorageResolver(password, data_dir=data_dir)
            initial_vault = {
                "logins": [],
                "cards": [],
                "contacts": [],
                "apiKeys": [
                    {"id": "k1", "name": "OPENAI_API_KEY", "key": "sk-unscoped", "notes": ""},
                    {"id": "k2", "name": "AGENT_A_KEY", "key": "sk-agent-a", "notes": "", "agents": ["agent-a"]},
                ],
            }
            (data_dir / VAULT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "record": storage.encrypt_base64(json.dumps(initial_vault), VAULT_FILENAME),
                    }
                ),
                encoding="utf-8",
            )

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            exported_vault = json.loads((cfg_dir / "vault.json").read_text(encoding="utf-8"))
            self.assertEqual(
                exported_vault["api_keys"],
                {"AGENT_A_KEY": "sk-agent-a", "OPENAI_API_KEY": "sk-unscoped"},
            )
            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_b_path = cfg_dir / "agents" / "agent-b" / "metadata.json"
            self.assertEqual(json.loads(meta_a_path.read_text(encoding="utf-8"))["preferences"].get("apiKeyNames"), ["AGENT_A_KEY"])
            self.assertNotIn("apiKeyNames", json.loads(meta_b_path.read_text(encoding="utf-8"))["preferences"])

            repair_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual([(op.resource_type, op.action) for op in repair_plan.operations], [("vault", "update")])
            self.assertEqual([(c.field, c.before, c.after) for c in repair_plan.operations[0].changes], [("unscopedApiKeys", ["OPENAI_API_KEY"], [])])

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            repaired_vault = read_vault_record(data_dir, storage)
            by_name = {item["name"]: item for item in repaired_vault["apiKeys"]}
            self.assertIn("agents", by_name["OPENAI_API_KEY"])
            self.assertEqual(by_name["OPENAI_API_KEY"]["agents"], [])
            self.assertEqual(by_name["AGENT_A_KEY"]["agents"], ["agent-a"])

            post_repair = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(post_repair.operations, ())
            self.assertEqual(post_repair.local_fingerprint, post_repair.remote_fingerprint)

            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["preferences"].pop("apiKeyNames", None)
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            cleared_vault = read_vault_record(data_dir, storage)
            for item in cleared_vault["apiKeys"]:
                self.assertIn("agents", item)
                self.assertEqual(item["agents"], [])

            final_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(final_plan.operations, ())
            self.assertEqual(final_plan.local_fingerprint, final_plan.remote_fingerprint)

    def test_vault_api_keys_scoping_property_invariant(self) -> None:
        rng = random.Random(20261207)
        password = "vault-prop-scope-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-vault-prop"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            storage = SafeStorageResolver(password, data_dir=data_dir)
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            base_agent = json.loads((cfg_dir / "agents" / "agent-b" / "metadata.json").read_text(encoding="utf-8"))
            (cfg_dir / "channels.json").write_text("[]\n", encoding="utf-8")
            (cfg_dir / "mcp.json").write_text("[]\n", encoding="utf-8")
            (cfg_dir / "workflows.json").write_text("[]\n", encoding="utf-8")
            settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
            settings["sidebarSections"] = []
            settings["routineFlows"] = []
            settings["routineFlowPositions"] = []
            (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

            all_agent_keys = ["alpha", "beta", "gamma", "delta"]
            all_key_names = ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "HF_TOKEN", "PLANE_API_KEY"]

            for step in range(28):
                agents_root = cfg_dir / "agents"
                for existing_dir in list(agents_root.iterdir()):
                    if existing_dir.is_dir():
                        shutil.rmtree(existing_dir)

                active_agents = sorted(rng.sample(all_agent_keys, rng.randint(0, 4)))
                active_keys = sorted(rng.sample(all_key_names, rng.randint(0, 5)))
                api_keys_map = {k: f"secret-{k}-{step}" for k in active_keys}
                expected_by_key: dict[str, list[str]] = {k: [] for k in active_keys}

                for a_key in active_agents:
                    assigned_keys = sorted(k for k in active_keys if rng.random() < 0.45)
                    agent_meta = copy.deepcopy(base_agent)
                    agent_meta["name"] = f"Vault Agent {a_key} {step}"
                    agent_meta["mcpServers"] = []
                    agent_meta["routines"] = []
                    agent_meta["preferences"] = {"autoApprove": True}
                    if assigned_keys:
                        agent_meta["preferences"]["apiKeyNames"] = assigned_keys
                    a_dir = agents_root / a_key
                    a_dir.mkdir(parents=True, exist_ok=True)
                    (a_dir / "metadata.json").write_text(json.dumps(agent_meta, indent=2) + "\n", encoding="utf-8")
                    for k in assigned_keys:
                        expected_by_key[k].append(a_key)

                (cfg_dir / "vault.json").write_text(
                    json.dumps(
                        {
                            "logins": [],
                            "cards": [],
                            "contact_info": [],
                            "api_keys": api_keys_map,
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )

                if step % 3 == 0 and active_keys:
                    corrupt_vault = read_vault_record(data_dir, storage)
                    injected_items = [
                        {
                            "id": f"inj-{idx}",
                            "name": k,
                            "key": f"old-{k}",
                            "notes": "",
                            **({"agents": ["stale-agent"]} if idx % 2 == 1 else {}),
                        }
                        for idx, k in enumerate(active_keys)
                    ]
                    corrupt_vault["apiKeys"] = injected_items
                    (data_dir / VAULT_FILENAME).write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "record": storage.encrypt_base64(json.dumps(corrupt_vault), VAULT_FILENAME),
                            }
                        ),
                        encoding="utf-8",
                    )

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents-ws",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post.operations, (), f"step={step}: {post.operations}")
                self.assertEqual(post.local_fingerprint, post.remote_fingerprint)

                agent_id_by_key = dict(post.agent_ids)
                vault_after = read_vault_record(data_dir, storage)
                self.assertEqual([item["name"] for item in vault_after["apiKeys"]], active_keys)
                for item in vault_after["apiKeys"]:
                    self.assertIn("agents", item)
                    self.assertIsInstance(item["agents"], list)
                    expected_ids = [agent_id_by_key[ak] for ak in expected_by_key[item["name"]]]
                    self.assertEqual(item["agents"], expected_ids)

    def test_export_apply_ordering_stable_across_timestamps_and_rebuilds(self) -> None:
        password = "ordering-stable-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-zebra', 'agent-a', 'Zebra', 'Run Z', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T12:00:00Z', 1, 'wait', 'skip', 'thread')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-zebra', 'r-zebra', '{\"kind\":\"daily\",\"time\":\"11:00\"}', '2026-12-06T11:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T12:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-alpha', 'agent-a', 'Alpha', 'Run A', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T03:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-alpha', 'r-alpha', '{\"kind\":\"daily\",\"time\":\"07:00\"}', '2026-12-06T07:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T03:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('o-zebra', 'agent-a', 'Once Z', 'OZ', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T12:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('to-zebra', 'o-zebra', '{\"kind\":\"once\",\"date\":\"2026-12-12\",\"time\":\"10:00\"}', '2026-12-12T10:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T12:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('o-alpha', 'agent-a', 'Once A', 'OA', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T10:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('to-alpha', 'o-alpha', '{\"kind\":\"once\",\"date\":\"2026-12-06\",\"time\":\"10:00\"}', '2026-12-06T10:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T10:00:00Z', 1)"
            )

            conn.execute(
                "INSERT INTO projection_channels VALUES ('ch-0-alpha', ?)",
                (
                    json.dumps(
                        {
                            "id": "ch-0-alpha",
                            "name": "alpha-room",
                            "title": "",
                            "instructions": "",
                            "members": [{"agentId": "agent-b"}, {"agentId": "agent-a"}],
                            "leadAgentId": "agent-b",
                            "archived": False,
                            "revision": 0,
                            "createdAt": "2026-12-05T01:00:00Z",
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-zeta', 'ch-1', 'CR Z', 'Z', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T12:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-zeta', 'cr-zeta', '{\"kind\":\"daily\",\"time\":\"12:00\"}', '2026-12-06T12:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T12:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-alpha', 'ch-1', 'CR A', 'A', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-alpha', 'cr-alpha', '{\"kind\":\"daily\",\"time\":\"07:00\"}', '2026-12-06T07:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-early', 'r-alpha', 'agent-a', 'agent-b', 'handoff A', '2026-12-06T12:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-alpha', 50.0, 60.0, '2026-12-06T12:00:00Z')"
            )
            conn.execute(
                "INSERT INTO workflows (workflow_id, title, strokes_json, created_at, updated_at) VALUES ('wf-alpha', 'Alpha Workflow', '[]', '2026-12-05T01:00:00Z', '2026-12-05T01:00:00Z')"
            )
            conn.commit()
            conn.close()

            (data_dir / "openbot-model-visibility-v1.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "zeta": {"hidden": ["z2", "z1"]},
                            "alpha": {"hidden": ["a2", "a1"]},
                        },
                    }
                ),
                encoding="utf-8",
            )

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            exp1 = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(exp1.returncode, 0, exp1.stderr)

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            channels_path = cfg_dir / "channels.json"
            workflows_path = cfg_dir / "workflows.json"
            settings_path = cfg_dir / "settings.json"
            server_path = cfg_dir / "server.json"

            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            self.assertEqual([r["key"] for r in meta_a["routines"]], ["r-alpha", "r-daily", "r-zebra"])
            self.assertNotIn("oneTimeRoutines", meta_a)
            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            self.assertEqual([c["key"] for c in channels], ["ch-0-alpha", "ch-1"])
            self.assertEqual(channels[0]["members"], ["agent-b", "agent-a"])
            self.assertEqual([r["key"] for r in channels[1]["routines"]], ["cr-1", "cr-alpha", "cr-zeta"])
            workflows = json.loads(workflows_path.read_text(encoding="utf-8"))
            self.assertEqual([w["title"] for w in workflows], ["Alpha Workflow", "Sample Workflow"])
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual([f["routineKey"] for f in settings["routineFlows"]], ["r-alpha", "r-daily"])
            self.assertEqual(
                [(p["agentKey"], p["nodeKey"]) for p in settings["routineFlowPositions"]],
                [("agent-a", "agent:agent-b"), ("agent-a", "routine:r-alpha")],
            )
            server = json.loads(server_path.read_text(encoding="utf-8"))
            self.assertEqual(
                server["modelVisibility"],
                [
                    {"provider": "alpha", "hidden": ["a1", "a2"]},
                    {"provider": "zeta", "hidden": ["z1", "z2"]},
                ],
            )

            snapshot_bytes = {
                path: path.read_bytes()
                for path in (meta_a_path, channels_path, workflows_path, settings_path, server_path)
            }

            meta_a["routines"] = list(reversed(meta_a["routines"]))
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
            channels[1]["routines"] = list(reversed(channels[1]["routines"]))
            channels_path.write_text(json.dumps(list(reversed(channels)), indent=2) + "\n", encoding="utf-8")
            workflows_path.write_text(json.dumps(list(reversed(workflows)), indent=2) + "\n", encoding="utf-8")
            settings["routineFlows"] = list(reversed(settings["routineFlows"]))
            settings["routineFlowPositions"] = list(reversed(settings["routineFlowPositions"]))
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            server["modelVisibility"] = [
                {"provider": "zeta", "hidden": ["z2", "z1"]},
                {"provider": "alpha", "hidden": ["a2", "a1"]},
            ]
            server_path.write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")

            plan_reordered = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan_reordered.operations, ())
            self.assertEqual(plan_reordered.local_fingerprint, plan_reordered.remote_fingerprint)

            for path, content in snapshot_bytes.items():
                path.write_bytes(content)

            for cycle in range(3):
                conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
                conn.execute(
                    "UPDATE projection_agent_routines SET updated_at = '2026-12-09T00:00:00Z' WHERE routine_id = ?",
                    ("r-zebra" if cycle % 2 == 0 else "r-alpha",),
                )
                conn.execute(
                    "UPDATE projection_channel_routines SET updated_at = '2026-12-09T00:00:00Z' WHERE routine_id = ?",
                    ("cr-zeta" if cycle % 2 == 0 else "cr-alpha",),
                )
                conn.execute(
                    "UPDATE workflows SET updated_at = '2026-12-09T00:00:00Z' WHERE workflow_id = ?",
                    ("wf-alpha" if cycle % 2 == 0 else "wf-1",),
                )
                conn.commit()
                conn.close()

                self.assertEqual(
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                    (),
                )
                exp_again = self._run_cli(
                    ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                    cwd=root,
                )
                self.assertEqual(exp_again.returncode, 0, exp_again.stderr)
                self.assertIn("(already current)", exp_again.stdout)

                meta_a_mut = json.loads(meta_a_path.read_text(encoding="utf-8"))
                meta_a_mut["name"] = f"Agent A Cycle {cycle}"
                meta_a_path.write_text(json.dumps(meta_a_mut, indent=2) + "\n", encoding="utf-8")
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                exp_post = self._run_cli(
                    ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                    cwd=root,
                )
                self.assertEqual(exp_post.returncode, 0, exp_post.stderr)
                self.assertIn("(already current)", exp_post.stdout)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            preserved_once = conn.execute(
                "SELECT routine_id, active FROM projection_agent_routines WHERE routine_id IN ('o-alpha', 'o-zebra') ORDER BY routine_id"
            ).fetchall()
            conn.close()
            self.assertEqual(preserved_once, [("o-alpha", 0), ("o-zebra", 1)])

    def test_randomized_ordering_convergence_across_shuffles_and_timestamps(self) -> None:
        rng = random.Random(20261208)
        password = "ordering-prop-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-prop-order"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            base_agent_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            base_routine = copy.deepcopy(base_agent_a["routines"][0])

            routine_keys = ["r-01", "r-02", "r-03", "r-04"]
            ch_routine_keys = ["cr-01", "cr-02", "cr-03"]
            wf_titles = ["Flow Alpha", "Flow Beta", "Flow Gamma"]
            channel_keys = ["ch-alpha", "ch-beta", "ch-gamma"]

            for step in range(20):
                chosen_routines = [
                    {
                        **copy.deepcopy(base_routine),
                        "key": rk,
                        "name": f"Routine {rk} {step}",
                        "active": True,
                    }
                    for rk in rng.sample(routine_keys, rng.randint(1, len(routine_keys)))
                ]
                rng.shuffle(chosen_routines)
                agent_a = copy.deepcopy(base_agent_a)
                agent_a["routines"] = chosen_routines
                meta_a_path.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

                channels = []
                for ck in rng.sample(channel_keys, rng.randint(1, len(channel_keys))):
                    cr_list = [
                        {
                            "key": f"{ck}-{rk}",
                            "name": f"{ck}-{rk}",
                            "instruction": "Check",
                            "active": True,
                            "timezone": "UTC",
                            "schedule": {"kind": "daily", "time": "09:00"},
                            "limitPolicy": "wait",
                            "missedPolicy": "skip",
                        }
                        for rk in rng.sample(ch_routine_keys, rng.randint(0, len(ch_routine_keys)))
                    ]
                    rng.shuffle(cr_list)
                    channels.append(
                        {
                            "key": ck,
                            "name": ck,
                            "title": "",
                            "instructions": "",
                            "members": ["agent-a"],
                            "lead": "agent-a",
                            "image": None,
                            "archived": False,
                            "routines": cr_list,
                        }
                    )
                rng.shuffle(channels)
                (cfg_dir / "channels.json").write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

                workflows = [
                    {"title": wt, "graph": {"nodes": [], "edges": [], "strokes": []}, "format": 1}
                    for wt in rng.sample(wf_titles, rng.randint(0, len(wf_titles)))
                ]
                rng.shuffle(workflows)
                (cfg_dir / "workflows.json").write_text(json.dumps(workflows, indent=2) + "\n", encoding="utf-8")

                settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
                flows = [
                    {
                        "routineKey": r["key"],
                        "fromAgentKey": "agent-a",
                        "toAgentKey": "agent-b",
                        "instruction": f"go {step}",
                    }
                    for r in chosen_routines
                    if rng.random() < 0.6
                ]
                rng.shuffle(flows)
                positions = [
                    {"agentKey": "agent-a", "nodeKey": f"routine:{r['key']}", "x": float(step), "y": 10.0}
                    for r in chosen_routines
                    if rng.random() < 0.6
                ]
                rng.shuffle(positions)
                settings["routineFlows"] = flows
                settings["routineFlowPositions"] = positions
                (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
                for rk in [r["key"] for r in chosen_routines]:
                    ts = f"2026-12-06T{rng.randint(10, 23):02d}:{rng.randint(10, 59):02d}:00Z"
                    conn.execute("UPDATE projection_agent_routines SET updated_at = ? WHERE routine_id = ?", (ts, rk))
                for wt in [w["title"] for w in workflows]:
                    ts = f"2026-12-06T{rng.randint(10, 23):02d}:{rng.randint(10, 59):02d}:00Z"
                    conn.execute("UPDATE workflows SET updated_at = ? WHERE title = ?", (ts, wt))
                conn.commit()
                conn.close()

                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

                rt_meta = json.loads(meta_a_path.read_text(encoding="utf-8"))
                self.assertEqual([r["key"] for r in rt_meta["routines"]], sorted(r["key"] for r in chosen_routines))
                self.assertNotIn("oneTimeRoutines", rt_meta)
                rt_channels = json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))
                self.assertEqual([c["key"] for c in rt_channels], sorted(c["key"] for c in channels))
                for c in rt_channels:
                    self.assertEqual([r["key"] for r in c["routines"]], sorted(r["key"] for r in c["routines"]))
                rt_workflows = json.loads((cfg_dir / "workflows.json").read_text(encoding="utf-8"))
                self.assertEqual([w["title"] for w in rt_workflows], sorted(w["title"] for w in workflows))
                rt_settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
                self.assertEqual(
                    [(f["routineKey"], f["fromAgentKey"], f["toAgentKey"]) for f in rt_settings["routineFlows"]],
                    sorted((f["routineKey"], f["fromAgentKey"], f["toAgentKey"]) for f in flows),
                )
                self.assertEqual(
                    [(p["agentKey"], p["nodeKey"]) for p in rt_settings.get("routineFlowPositions", [])],
                    sorted((p["agentKey"], p["nodeKey"]) for p in positions),
                )
                post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post.operations, (), f"step={step}: {post.operations}")

                roundtrip_dir = root / f"rt-order-{step}"
                roundtrip_dir.mkdir()
                export_openbot(output_dir=roundtrip_dir, openbot_data_dir=data_dir, vault_key=password)
                fresh_channels = json.loads((roundtrip_dir / "channels.json").read_text(encoding="utf-8"))
                self.assertEqual([c["key"] for c in fresh_channels], sorted(c["key"] for c in fresh_channels))
                fresh_post = plan_openbot(config_dir=roundtrip_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(fresh_post.operations, (), f"fresh step={step}: {fresh_post.operations}")

    def _assert_valid_openbot_sidebar_layout_file(self, data_dir: Path) -> dict[str, Any]:
        layout_path = data_dir / SIDEBAR_LAYOUT_FILENAME
        self.assertTrue(layout_path.is_file())
        self.assertEqual(stat.S_IMODE(layout_path.stat().st_mode), 0o600)
        parsed = json.loads(layout_path.read_text(encoding="utf-8"))
        self.assertIsInstance(parsed, dict)
        self.assertEqual(validate_sidebar_layout_payload(parsed), ())
        self.assertEqual(parsed.get("version"), 2)
        self.assertNotIsInstance(parsed.get("version"), bool)
        revision = parsed.get("revision")
        self.assertIsInstance(revision, int)
        self.assertNotIsInstance(revision, bool)
        self.assertGreaterEqual(revision, 0)

        sections = parsed["sections"]
        self.assertLessEqual(len(sections), SIDEBAR_SECTIONS_LIMIT)
        seen_ids: set[str] = set()
        seen_names: set[str] = set()
        for sec in sections:
            sid = sec["id"]
            name = sec["name"]
            self.assertTrue(is_uuid_v4(sid), f"invalid section UUID v4: {sid!r}")
            self.assertNotIn(sid, seen_ids)
            seen_ids.add(sid)
            self.assertEqual(name, name.strip())
            self.assertTrue(name)
            self.assertLessEqual(len(name), SIDEBAR_SECTION_NAME_LIMIT)
            self.assertNotIn(name.casefold(), seen_names)
            seen_names.add(name.casefold())
            if "parentId" in sec:
                self.assertIsInstance(sec["parentId"], str)

        order = parsed["order"]
        self.assertEqual(
            set(order),
            {SIDEBAR_PEOPLE_SECTION_ID, SIDEBAR_UNASSIGNED_SECTION_ID, *seen_ids},
        )
        self.assertEqual(len(order), len(set(order)))
        resolved_parents = resolve_sidebar_folder_parents(sections, order)
        for sec in sections:
            if "parentId" in sec:
                self.assertEqual(resolved_parents.get(sec["id"]), sec["parentId"])
            self.assertLess(
                len(sidebar_folder_ancestors(resolved_parents, sec["id"])),
                SIDEBAR_MAX_FOLDER_DEPTH,
            )
        self.assertEqual(order, sidebar_folder_tree_order(order, resolved_parents))

        assignments = parsed["agentAssignments"]
        for chat_id, sec_id in assignments.items():
            self.assertTrue(chat_id)
            self.assertLessEqual(len(chat_id), SIDEBAR_IDENTIFIER_LIMIT)
            self.assertIn(sec_id, seen_ids)

        agent_order = parsed["agentOrder"]
        self.assertEqual(len(agent_order), len(set(agent_order)))
        for chat_id in agent_order:
            self.assertTrue(chat_id)
            self.assertLessEqual(len(chat_id), SIDEBAR_IDENTIFIER_LIMIT)
        return parsed

    def test_sidebar_layout_lifecycle_nested_channels_repair_and_order_preservation(self) -> None:
        password = "sidebar-lifecycle-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            layout_path = data_dir / SIDEBAR_LAYOUT_FILENAME
            settings_path = cfg_dir / "settings.json"

            layout_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "revision": 3,
                        "sections": [{"id": "section-legacy", "name": "Core"}],
                        "order": ["section-legacy"],
                        "agentAssignments": {"agent-a": "section-legacy"},
                        "agentOrder": ["agent-a"],
                    }
                ),
                encoding="utf-8",
            )
            repair_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual([(op.resource_type, op.key) for op in repair_plan.operations], [("settings", "settings")])
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            repaired = self._assert_valid_openbot_sidebar_layout_file(data_dir)
            self.assertEqual(repaired["revision"], 4)
            core_id = repaired["sections"][0]["id"]
            self.assertNotEqual(core_id, "section-legacy")
            self.assertEqual(repaired["order"], ["people", "unassigned", core_id])
            self.assertEqual(repaired["agentAssignments"], {"agent-a": core_id})
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            settings["sidebarSections"] = [
                {"name": "Level2", "parent": "Level1", "agentKeys": ["agent-b"], "channelKeys": ["ch-1"]},
                {"name": "Level1", "parent": "Level0", "agentKeys": [], "channelKeys": []},
                {"name": "Level0", "agentKeys": ["agent-a"], "channelKeys": []},
            ]
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            nested = self._assert_valid_openbot_sidebar_layout_file(data_dir)
            sec_by_name = {sec["name"]: sec for sec in nested["sections"]}
            self.assertNotIn("parentId", sec_by_name["Level0"])
            self.assertEqual(sec_by_name["Level1"]["parentId"], sec_by_name["Level0"]["id"])
            self.assertEqual(sec_by_name["Level2"]["parentId"], sec_by_name["Level1"]["id"])
            self.assertEqual(
                nested["order"],
                ["people", "unassigned", sec_by_name["Level0"]["id"], sec_by_name["Level1"]["id"], sec_by_name["Level2"]["id"]],
            )
            self.assertEqual(
                nested["agentAssignments"],
                {
                    "agent-a": sec_by_name["Level0"]["id"],
                    "agent-b": sec_by_name["Level2"]["id"],
                    "ch-1": sec_by_name["Level2"]["id"],
                },
            )

            custom_order = [
                "unassigned",
                sec_by_name["Level0"]["id"],
                sec_by_name["Level1"]["id"],
                sec_by_name["Level2"]["id"],
                "people",
            ]
            custom_agent_order = ["ch-1", "agent-b", "agent-a"]
            nested_reordered = {
                **nested,
                "order": custom_order,
                "agentOrder": custom_agent_order,
            }
            layout_path.write_text(json.dumps(nested_reordered), encoding="utf-8")
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["title"] = "Updated Title"
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            after_unrelated = self._assert_valid_openbot_sidebar_layout_file(data_dir)
            self.assertEqual(after_unrelated["revision"], nested["revision"])
            self.assertEqual(after_unrelated["order"], custom_order)
            self.assertEqual(after_unrelated["agentOrder"], custom_agent_order)

            settings["sidebarSections"] = [
                {"name": "Level2", "agentKeys": ["agent-b"], "channelKeys": ["ch-1"]},
                {"name": "Level0", "agentKeys": ["agent-a"], "channelKeys": []},
            ]
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            reparented = self._assert_valid_openbot_sidebar_layout_file(data_dir)
            rep_by_name = {sec["name"]: sec for sec in reparented["sections"]}
            self.assertEqual(set(rep_by_name), {"Level0", "Level2"})
            self.assertNotIn("parentId", rep_by_name["Level2"])
            self.assertEqual(
                reparented["order"],
                ["unassigned", rep_by_name["Level0"]["id"], rep_by_name["Level2"]["id"], "people"],
            )
            self.assertEqual(reparented["agentOrder"], custom_agent_order)

            rt_dir = root / "rt-cfg"
            rt_dir.mkdir()
            export_openbot(output_dir=rt_dir, openbot_data_dir=data_dir, vault_key=password)
            rt_settings = json.loads((rt_dir / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(
                rt_settings["sidebarSections"],
                [
                    {"name": "Level0", "agentKeys": ["agent-a"], "channelKeys": []},
                    {"name": "Level2", "agentKeys": ["agent-b"], "channelKeys": ["ch-1"]},
                ],
            )

            fresh_data = root / "fresh-openbot-data"
            fresh_data.mkdir()
            create_empty_v73_db(fresh_data / OPENBOT_DB_FILENAME)
            fresh_cfg = root / "fresh-cfg"
            shutil.copytree(cfg_dir, fresh_cfg, ignore=shutil.ignore_patterns(".cache"))
            fresh_settings = json.loads((fresh_cfg / "settings.json").read_text(encoding="utf-8"))
            fresh_settings["sidebarSections"] = []
            (fresh_cfg / "settings.json").write_text(json.dumps(fresh_settings, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=fresh_cfg,
                openbot_data_dir=fresh_data,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertFalse((fresh_data / SIDEBAR_LAYOUT_FILENAME).exists())

    def test_sidebar_layout_property_nested_channels_and_ui_order_convergence(self) -> None:
        rng = random.Random(20261209)
        password = "sidebar-prop-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-prop-sidebar"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            base_agent = json.loads((cfg_dir / "agents" / "agent-b" / "metadata.json").read_text(encoding="utf-8"))
            all_agents = ["alpha", "beta", "gamma", "delta"]
            all_channels = ["ch-alpha", "ch-beta", "ch-gamma"]

            for step in range(30):
                agents_root = cfg_dir / "agents"
                for d in list(agents_root.iterdir()):
                    if d.is_dir():
                        shutil.rmtree(d)

                active_agents = sorted(rng.sample(all_agents, rng.randint(1, len(all_agents))))
                for ak in active_agents:
                    agent_dir = agents_root / ak
                    agent_dir.mkdir()
                    entry = copy.deepcopy(base_agent)
                    entry["name"] = f"Agent {ak}"
                    entry["routines"] = []
                    entry["preferences"] = {"autoApprove": True}
                    (agent_dir / "metadata.json").write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")

                active_channels = sorted(rng.sample(all_channels, rng.randint(0, len(all_channels))))
                channels_payload = [
                    {
                        "key": ck,
                        "name": ck,
                        "title": "",
                        "instructions": "",
                        "members": [active_agents[0]],
                        "lead": active_agents[0],
                        "image": None,
                        "archived": False,
                        "routines": [],
                    }
                    for ck in active_channels
                ]
                (cfg_dir / "channels.json").write_text(json.dumps(channels_payload, indent=2) + "\n", encoding="utf-8")
                (cfg_dir / "workflows.json").write_text("[]\n", encoding="utf-8")
                (cfg_dir / "vault.json").write_text(
                    json.dumps({"logins": [], "cards": [], "contact_info": [], "api_keys": {}}, indent=2) + "\n",
                    encoding="utf-8",
                )

                n_sections = rng.randint(1, 8)
                sec_names = [f"Folder-{step}-{i}" for i in range(n_sections)]
                depths: dict[str, int] = {}
                sections_spec: list[dict[str, Any]] = []
                for idx, sname in enumerate(sec_names):
                    eligible_parents = [prev for prev in sec_names[:idx] if depths[prev] < SIDEBAR_MAX_FOLDER_DEPTH - 1]
                    parent_name = rng.choice(eligible_parents) if eligible_parents and rng.random() < 0.6 else None
                    depths[sname] = 0 if parent_name is None else depths[parent_name] + 1
                    spec: dict[str, Any] = {"name": sname, "agentKeys": [], "channelKeys": []}
                    if parent_name is not None:
                        spec["parent"] = parent_name
                    sections_spec.append(spec)

                for ak in active_agents:
                    if rng.random() < 0.8:
                        rng.choice(sections_spec)["agentKeys"].append(ak)
                for ck in active_channels:
                    if rng.random() < 0.8:
                        rng.choice(sections_spec)["channelKeys"].append(ck)
                for spec in sections_spec:
                    rng.shuffle(spec["agentKeys"])
                    rng.shuffle(spec["channelKeys"])
                rng.shuffle(sections_spec)

                settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
                settings["sidebarSections"] = sections_spec
                settings["routineFlows"] = []
                settings["routineFlowPositions"] = []
                (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                stored_layout = self._assert_valid_openbot_sidebar_layout_file(data_dir)

                plan_after = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(plan_after.operations, (), f"step={step}: {plan_after.operations}")

                shuffled_order = list(stored_layout["order"])
                rng.shuffle(shuffled_order)
                parents_map = resolve_sidebar_folder_parents(stored_layout["sections"], shuffled_order)
                valid_reordered_order = sidebar_folder_tree_order(shuffled_order, parents_map)
                all_chat_ids = list(dict(plan_after.agent_ids).values()) + list(dict(plan_after.channel_ids).values())
                reordered_agents = rng.sample(all_chat_ids, rng.randint(0, len(all_chat_ids)))
                (data_dir / SIDEBAR_LAYOUT_FILENAME).write_text(
                    json.dumps(
                        {
                            **stored_layout,
                            "order": valid_reordered_order,
                            "agentOrder": reordered_agents,
                        }
                    ),
                    encoding="utf-8",
                )
                os.chmod(data_dir / SIDEBAR_LAYOUT_FILENAME, 0o600)

                plan_after_ui_drag = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(plan_after_ui_drag.operations, (), f"step={step} after ui drag")

                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                bound_settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
                expected_canonical = sorted(
                    (
                        {
                            "name": s["name"],
                            **({"parent": s["parent"]} if "parent" in s else {}),
                            "agentKeys": sorted(s["agentKeys"]),
                            "channelKeys": sorted(s["channelKeys"]),
                        }
                        for s in sections_spec
                    ),
                    key=lambda s: s["name"],
                )
                self.assertEqual(bound_settings["sidebarSections"], expected_canonical)
                self.assertEqual(
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                    (),
                )

                rt_dir = root / f"rt-sidebar-{step}"
                rt_dir.mkdir()
                export_openbot(output_dir=rt_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(
                    plan_openbot(config_dir=rt_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                    (),
                )

    def _assert_valid_openbot_sidebar_pins_file(self, data_dir: Path) -> dict[str, Any]:
        pins_path = data_dir / SIDEBAR_PINS_FILENAME
        self.assertTrue(pins_path.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(pins_path.stat().st_mode), 0o600)
        parsed = json.loads(pins_path.read_text(encoding="utf-8"))
        self.assertFalse(isinstance(parsed.get("version"), bool))
        self.assertEqual(parsed.get("version"), 1)
        members = parsed.get("members")
        self.assertIsInstance(members, dict)
        owner = members.get("owner")
        self.assertIsInstance(owner, dict)
        self.assertIsInstance(owner.get("updatedAt"), str)
        self.assertTrue(owner.get("updatedAt"))
        items = owner.get("items")
        self.assertIsInstance(items, list)
        self.assertLessEqual(len(items), SIDEBAR_PIN_LIMIT)
        seen: set[tuple[str, str]] = set()
        for item in items:
            self.assertIsInstance(item, dict)
            kind = item.get("kind")
            if kind in {"agent", "channel"}:
                self.assertEqual(set(item.keys()), {"kind", "id"})
                item_id = item.get("id")
                self.assertIsInstance(item_id, str)
                self.assertTrue(0 < len(item_id) <= SIDEBAR_IDENTIFIER_LIMIT)
                pin_key = (kind, item_id)
                self.assertNotIn(pin_key, seen)
                seen.add(pin_key)
        return parsed

    def test_channel_pins_lifecycle_order_preservation_and_cleanup(self) -> None:
        password = "channel-pins-lifecycle-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            meta_b_path = cfg_dir / "agents" / "agent-b" / "metadata.json"
            meta_b = json.loads(meta_b_path.read_text(encoding="utf-8"))
            meta_b["preferences"]["pinned"] = True
            meta_b_path.write_text(json.dumps(meta_b, indent=2) + "\n", encoding="utf-8")

            channels_path = cfg_dir / "channels.json"
            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            channels.extend(
                [
                    {
                        "key": "ch-2",
                        "name": "ops",
                        "title": "Ops",
                        "instructions": "",
                        "members": ["agent-a"],
                        "lead": "agent-a",
                        "image": None,
                        "archived": False,
                        "pinned": True,
                        "routines": [],
                    },
                    {
                        "key": "ch-3",
                        "name": "random",
                        "title": "Random",
                        "instructions": "",
                        "members": ["agent-b"],
                        "lead": "agent-b",
                        "image": None,
                        "archived": False,
                        "routines": [],
                    },
                ]
            )
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            setup_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(setup_plan.operations, ())
            ch_ids = dict(setup_plan.channel_ids)
            ch2_id = ch_ids["ch-2"]
            ch3_id = ch_ids["ch-3"]

            pins_path = data_dir / SIDEBAR_PINS_FILENAME
            interleaved_items = [
                {"kind": "agent", "id": "agent-a"},
                {"kind": "channel", "id": "ch-1"},
                {"kind": "agent", "id": "agent-b"},
                {"kind": "channel", "id": ch2_id},
                {"kind": "future-widget", "id": "w-1"},
            ]
            other_member = {
                "items": [{"kind": "channel", "id": ch2_id}],
                "updatedAt": "2026-12-05T12:00:00Z",
            }
            initial_updated_at = "2026-12-05T12:00:00Z"
            pins_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "members": {
                            "owner": {
                                "items": interleaved_items,
                                "updatedAt": initial_updated_at,
                            },
                            "member-2": other_member,
                        },
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(pins_path, 0o600)

            exp_dir = root / "exp-check"
            exp_dir.mkdir()
            export_openbot(output_dir=exp_dir, openbot_data_dir=data_dir, vault_key=password)
            exp_channels = {c["key"]: c for c in json.loads((exp_dir / "channels.json").read_text(encoding="utf-8"))}
            self.assertTrue(exp_channels["ch-1"]["pinned"])
            self.assertTrue(exp_channels[ch2_id]["pinned"])
            self.assertNotIn("pinned", exp_channels[ch3_id])
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["title"] = "Updated Title For Unrelated Apply"
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            after_unrelated = self._assert_valid_openbot_sidebar_pins_file(data_dir)
            self.assertEqual(after_unrelated["members"]["owner"]["items"], interleaved_items)
            self.assertEqual(after_unrelated["members"]["owner"]["updatedAt"], initial_updated_at)
            self.assertEqual(after_unrelated["members"]["member-2"], other_member)

            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            for ch in channels:
                if ch["key"] == "ch-3":
                    ch["pinned"] = True
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            after_pin_add = self._assert_valid_openbot_sidebar_pins_file(data_dir)
            self.assertEqual(
                after_pin_add["members"]["owner"]["items"],
                [*interleaved_items, {"kind": "channel", "id": ch3_id}],
            )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            for ch in channels:
                if ch["key"] == "ch-1":
                    ch.pop("pinned", None)
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            after_unpin = self._assert_valid_openbot_sidebar_pins_file(data_dir)
            self.assertEqual(
                after_unpin["members"]["owner"]["items"],
                [
                    {"kind": "agent", "id": "agent-a"},
                    {"kind": "agent", "id": "agent-b"},
                    {"kind": "channel", "id": ch2_id},
                    {"kind": "future-widget", "id": "w-1"},
                    {"kind": "channel", "id": ch3_id},
                ],
            )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            channels = [c for c in json.loads(channels_path.read_text(encoding="utf-8")) if c["key"] != "ch-2"]
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            after_delete = self._assert_valid_openbot_sidebar_pins_file(data_dir)
            self.assertEqual(
                after_delete["members"]["owner"]["items"],
                [
                    {"kind": "agent", "id": "agent-a"},
                    {"kind": "agent", "id": "agent-b"},
                    {"kind": "future-widget", "id": "w-1"},
                    {"kind": "channel", "id": ch3_id},
                ],
            )
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            db_ch_ids = {row[0] for row in conn.execute("SELECT channel_id FROM projection_channels").fetchall()}
            conn.close()
            self.assertNotIn(ch2_id, db_ch_ids)
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            channels.append(
                {
                    "key": "ch-brand-new",
                    "name": "brand-new",
                    "title": "Brand New",
                    "instructions": "",
                    "members": ["agent-a"],
                    "lead": "agent-a",
                    "image": None,
                    "archived": False,
                    "pinned": True,
                    "routines": [],
                }
            )
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            plan_after_create = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan_after_create.operations, ())
            brand_new_id = dict(plan_after_create.channel_ids)["ch-brand-new"]
            after_create = self._assert_valid_openbot_sidebar_pins_file(data_dir)
            self.assertEqual(
                after_create["members"]["owner"]["items"],
                [
                    {"kind": "agent", "id": "agent-a"},
                    {"kind": "agent", "id": "agent-b"},
                    {"kind": "future-widget", "id": "w-1"},
                    {"kind": "channel", "id": ch3_id},
                    {"kind": "channel", "id": brand_new_id},
                ],
            )
            self.assertEqual(after_create["members"]["member-2"], other_member)

            rt_dir = root / "rt-cfg"
            rt_dir.mkdir()
            export_openbot(output_dir=rt_dir, openbot_data_dir=data_dir, vault_key=password)
            rt_channels = {c["key"]: c for c in json.loads((rt_dir / "channels.json").read_text(encoding="utf-8"))}
            self.assertTrue(rt_channels[brand_new_id]["pinned"])
            self.assertTrue(rt_channels[ch3_id]["pinned"])
            self.assertNotIn("pinned", rt_channels["ch-1"])

            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            bound_channels = {c["key"]: c for c in json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))}
            self.assertTrue(bound_channels["ch-brand-new"]["pinned"])
            self.assertTrue(bound_channels["ch-3"]["pinned"])
            self.assertNotIn("pinned", bound_channels["ch-1"])

            fresh_data = root / "fresh-openbot-data"
            fresh_data.mkdir()
            create_empty_v73_db(fresh_data / OPENBOT_DB_FILENAME)
            fresh_cfg = root / "fresh-cfg"
            shutil.copytree(cfg_dir, fresh_cfg, ignore=shutil.ignore_patterns(".cache"))
            for agent_dir in (fresh_cfg / "agents").iterdir():
                if agent_dir.is_dir():
                    mpath = agent_dir / "metadata.json"
                    mdata = json.loads(mpath.read_text(encoding="utf-8"))
                    mdata.get("preferences", {}).pop("pinned", None)
                    mpath.write_text(json.dumps(mdata, indent=2) + "\n", encoding="utf-8")
            fresh_channels = json.loads((fresh_cfg / "channels.json").read_text(encoding="utf-8"))
            for ch in fresh_channels:
                ch.pop("pinned", None)
            (fresh_cfg / "channels.json").write_text(json.dumps(fresh_channels, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=fresh_cfg,
                openbot_data_dir=fresh_data,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertFalse((fresh_data / SIDEBAR_PINS_FILENAME).exists())

    def test_sidebar_pins_property_convergence_order_and_openbot_contract(self) -> None:
        rng = random.Random(20261210)
        password = "pins-prop-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-prop-pins"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            base_agent = json.loads((cfg_dir / "agents" / "agent-b" / "metadata.json").read_text(encoding="utf-8"))
            all_agents = ["alpha", "beta", "gamma", "delta"]
            all_channels = ["ch-alpha", "ch-beta", "ch-gamma", "ch-delta"]

            for step in range(30):
                agents_root = cfg_dir / "agents"
                for d in list(agents_root.iterdir()):
                    if d.is_dir():
                        shutil.rmtree(d)

                active_agents = sorted(rng.sample(all_agents, rng.randint(1, len(all_agents))))
                desired_pinned_agents: set[str] = set()
                for ak in active_agents:
                    agent_dir = agents_root / ak
                    agent_dir.mkdir()
                    entry = copy.deepcopy(base_agent)
                    entry["name"] = f"Agent {ak}"
                    entry["routines"] = []
                    prefs: dict[str, Any] = {"autoApprove": True}
                    is_pinned = rng.random() < 0.5
                    if is_pinned:
                        prefs["pinned"] = True
                        desired_pinned_agents.add(ak)
                    elif rng.random() < 0.5:
                        prefs["pinned"] = False
                    entry["preferences"] = prefs
                    (agent_dir / "metadata.json").write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")

                active_channels = sorted(rng.sample(all_channels, rng.randint(0, len(all_channels))))
                desired_pinned_channels: set[str] = set()
                channels_payload: list[dict[str, Any]] = []
                for ck in active_channels:
                    ch_entry: dict[str, Any] = {
                        "key": ck,
                        "name": ck,
                        "title": "",
                        "instructions": "",
                        "members": [active_agents[0]],
                        "lead": active_agents[0],
                        "image": None,
                        "archived": False,
                        "routines": [],
                    }
                    is_pinned = rng.random() < 0.5
                    if is_pinned:
                        ch_entry["pinned"] = True
                        desired_pinned_channels.add(ck)
                    elif rng.random() < 0.5:
                        ch_entry["pinned"] = False
                    channels_payload.append(ch_entry)

                (cfg_dir / "channels.json").write_text(json.dumps(channels_payload, indent=2) + "\n", encoding="utf-8")
                (cfg_dir / "workflows.json").write_text("[]\n", encoding="utf-8")
                (cfg_dir / "vault.json").write_text(
                    json.dumps({"logins": [], "cards": [], "contact_info": [], "api_keys": {}}, indent=2) + "\n",
                    encoding="utf-8",
                )
                settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
                settings["sidebarSections"] = []
                settings["routineFlows"] = []
                settings["routineFlowPositions"] = []
                (cfg_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                stored_pins = self._assert_valid_openbot_sidebar_pins_file(data_dir)
                plan_after = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(plan_after.operations, (), f"step={step}: {plan_after.operations}")

                agent_id_by_key = dict(plan_after.agent_ids)
                channel_id_by_key = dict(plan_after.channel_ids)
                expected_agent_ids = {agent_id_by_key[k] for k in desired_pinned_agents}
                expected_channel_ids = {channel_id_by_key[k] for k in desired_pinned_channels}
                stored_items = stored_pins["members"]["owner"]["items"]
                self.assertEqual(
                    {item["id"] for item in stored_items if item["kind"] == "agent"},
                    expected_agent_ids,
                )
                self.assertEqual(
                    {item["id"] for item in stored_items if item["kind"] == "channel"},
                    expected_channel_ids,
                )

                shuffled_items = list(stored_items)
                rng.shuffle(shuffled_items)
                shuffled_payload = {
                    **stored_pins,
                    "members": {
                        **stored_pins["members"],
                        "owner": {
                            "items": shuffled_items,
                            "updatedAt": f"2026-12-10T00:00:{step:02d}Z",
                        },
                    },
                }
                pins_path = data_dir / SIDEBAR_PINS_FILENAME
                pins_path.write_text(json.dumps(shuffled_payload), encoding="utf-8")
                os.chmod(pins_path, 0o600)

                plan_after_shuffle = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(plan_after_shuffle.operations, (), f"step={step} after ui shuffle")

                first_agent_meta_path = cfg_dir / "agents" / active_agents[0] / "metadata.json"
                first_meta = json.loads(first_agent_meta_path.read_text(encoding="utf-8"))
                first_meta["title"] = f"Title step {step}"
                first_agent_meta_path.write_text(json.dumps(first_meta, indent=2) + "\n", encoding="utf-8")
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                after_unrelated = self._assert_valid_openbot_sidebar_pins_file(data_dir)
                self.assertEqual(after_unrelated["members"]["owner"]["items"], shuffled_items)
                self.assertEqual(
                    after_unrelated["members"]["owner"]["updatedAt"],
                    f"2026-12-10T00:00:{step:02d}Z",
                )

                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                bound_channels = {
                    c["key"]: c
                    for c in json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))
                }
                for ck in active_channels:
                    if ck in desired_pinned_channels:
                        self.assertTrue(bound_channels[ck]["pinned"])
                    else:
                        self.assertNotIn("pinned", bound_channels[ck])
                for ak in active_agents:
                    bound_meta = json.loads(
                        (cfg_dir / "agents" / ak / "metadata.json").read_text(encoding="utf-8")
                    )
                    if ak in desired_pinned_agents:
                        self.assertTrue(bound_meta["preferences"]["pinned"])
                    else:
                        self.assertNotIn("pinned", bound_meta.get("preferences", {}))
                self.assertEqual(
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                    (),
                )

                rt_dir = root / f"rt-pins-{step}"
                rt_dir.mkdir()
                export_openbot(output_dir=rt_dir, openbot_data_dir=data_dir, vault_key=password)
                rt_channels = {
                    c["key"]: c
                    for c in json.loads((rt_dir / "channels.json").read_text(encoding="utf-8"))
                }
                for ck in active_channels:
                    cid = channel_id_by_key[ck]
                    if ck in desired_pinned_channels:
                        self.assertTrue(rt_channels[cid]["pinned"])
                    else:
                        self.assertNotIn("pinned", rt_channels[cid])
                self.assertEqual(
                    plan_openbot(config_dir=rt_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                    (),
                )

    def test_context_compaction_sizes_lifecycle_reset_and_legacy_migration(self) -> None:
        password = "apply-compaction-pw"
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
            server = json.loads(server_path.read_text(encoding="utf-8"))
            self.assertEqual(server["contextCompactionSizes"], [])

            server["contextCompactionSizes"] = [
                {"provider": "pi", "tokens": 600_000},
                {"provider": "opencode", "tokens": 1_000_000},
                {"provider": "codex", "tokens": None},
                {"provider": "claude", "tokens": None},
            ]
            server_path.write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")

            plan_res = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
            self.assertIn("+ contextCompactionSizes.claude: null", plan_res.stdout)
            self.assertIn("+ contextCompactionSizes.codex: null", plan_res.stdout)
            self.assertIn("+ contextCompactionSizes.opencode: 1000000", plan_res.stdout)
            self.assertIn("+ contextCompactionSizes.pi: 600000", plan_res.stdout)

            apply_res = self._run_cli(
                [
                    "apply",
                    "--dir",
                    str(cfg_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    password,
                    "--auto-approve",
                ],
                cwd=root,
            )
            self.assertEqual(apply_res.returncode, 0, apply_res.stderr)
            self.assertIn("Apply complete!", apply_res.stdout)

            claude_file = data_dir / SERVER_PREFERENCE_FILES["claudeCompactWindow"]
            sizes_file = data_dir / SERVER_PREFERENCE_FILES["contextCompactionSizes"]
            self.assertEqual(
                json.loads(claude_file.read_text(encoding="utf-8")),
                {"version": 1, "tokens": None},
            )
            self.assertEqual(
                json.loads(sizes_file.read_text(encoding="utf-8")),
                {
                    "version": 1,
                    "sizes": {
                        "codex": None,
                        "opencode": 1_000_000,
                        "pi": 600_000,
                    },
                },
            )

            plan_clean = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(plan_clean.returncode, 0, plan_clean.stderr)
            self.assertEqual(plan_clean.stdout, "No changes.\n")

            reexport = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(reexport.returncode, 0, reexport.stderr)
            self.assertIn("(updated)", reexport.stdout)
            self.assertEqual(
                json.loads(server_path.read_text(encoding="utf-8"))["contextCompactionSizes"],
                [
                    {"provider": "claude", "tokens": None},
                    {"provider": "codex", "tokens": None},
                    {"provider": "opencode", "tokens": 1_000_000},
                    {"provider": "pi", "tokens": 600_000},
                ],
            )
            reexport_again = self._run_cli(
                ["export", "--output", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(reexport_again.returncode, 0, reexport_again.stderr)
            self.assertIn("(already current)", reexport_again.stdout)

            server["contextCompactionSizes"] = [
                {"provider": "claude", "tokens": None},
                {"provider": "codex", "tokens": None},
                {"provider": "opencode", "tokens": 1_000_000},
                {"provider": "pi", "tokens": 400_000},
            ]
            server_path.write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")
            plan_update = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(plan_update.returncode, 0, plan_update.stderr)
            self.assertIn("~ contextCompactionSizes.pi: 600000 -> 400000", plan_update.stdout)
            apply_update = self._run_cli(
                [
                    "apply",
                    "--dir",
                    str(cfg_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    password,
                    "--auto-approve",
                ],
                cwd=root,
            )
            self.assertEqual(apply_update.returncode, 0, apply_update.stderr)

            server["contextCompactionSizes"] = [
                {"provider": "codex", "tokens": None},
                {"provider": "opencode", "tokens": 1_000_000},
            ]
            server_path.write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")

            plan_remove = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(plan_remove.returncode, 0, plan_remove.stderr)
            self.assertIn("- contextCompactionSizes.claude: null", plan_remove.stdout)
            self.assertIn("- contextCompactionSizes.pi: 400000", plan_remove.stdout)

            apply_reset = self._run_cli(
                [
                    "apply",
                    "--dir",
                    str(cfg_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    password,
                    "--auto-approve",
                ],
                cwd=root,
            )
            self.assertEqual(apply_reset.returncode, 0, apply_reset.stderr)
            self.assertEqual(
                json.loads(claude_file.read_text(encoding="utf-8")),
                {"version": 1, "tokens": 200_000},
            )
            self.assertEqual(
                json.loads(sizes_file.read_text(encoding="utf-8")),
                {
                    "version": 1,
                    "sizes": {
                        "codex": None,
                        "opencode": 1_000_000,
                    },
                },
            )

            sizes_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "sizes": {
                            "codex": None,
                            "opencode": 1_000_000,
                            "pi": 200_000,
                        },
                    }
                ),
                encoding="utf-8",
            )
            plan_explicit_default = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(plan_explicit_default.returncode, 0, plan_explicit_default.stderr)
            self.assertEqual(plan_explicit_default.stdout, "No changes.\n")

            legacy_server = {k: v for k, v in server.items() if k != "contextCompactionSizes"}
            legacy_server["claudeCompactWindow"] = None
            server_path.write_text(json.dumps(legacy_server, indent=2) + "\n", encoding="utf-8")
            claude_file.write_text(json.dumps({"version": 1, "tokens": None}), encoding="utf-8")
            sizes_file.unlink()

            plan_legacy_synced = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(plan_legacy_synced.returncode, 0, plan_legacy_synced.stderr)
            self.assertEqual(plan_legacy_synced.stdout, "No changes.\n")

            claude_file.write_text(json.dumps({"version": 1, "tokens": 200_000}), encoding="utf-8")
            plan_legacy_diff = self._run_cli(
                ["plan", "--dir", str(cfg_dir), "--openbot-dir", str(data_dir), "--vault-key", password],
                cwd=root,
            )
            self.assertEqual(plan_legacy_diff.returncode, 0, plan_legacy_diff.stderr)
            self.assertIn("+ contextCompactionSizes.claude: null", plan_legacy_diff.stdout)

            apply_legacy = self._run_cli(
                [
                    "apply",
                    "--dir",
                    str(cfg_dir),
                    "--openbot-dir",
                    str(data_dir),
                    "--vault-key",
                    password,
                    "--auto-approve",
                ],
                cwd=root,
            )
            self.assertEqual(apply_legacy.returncode, 0, apply_legacy.stderr)
            self.assertEqual(
                json.loads(claude_file.read_text(encoding="utf-8")),
                {"version": 1, "tokens": None},
            )
            self.assertEqual(
                json.loads(sizes_file.read_text(encoding="utf-8")),
                {"version": 1, "sizes": {}},
            )

    def test_root_apply_preserves_service_user_ownership_and_workspace_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service_home = root / "var" / "lib" / "openbot"
            data_dir = service_home / ".config" / "OpenBot"
            cfg_dir = root / "config"
            password = "hosted-v11-password"

            data_dir.mkdir(parents=True)
            create_empty_v73_db(data_dir / OPENBOT_DB_FILENAME)
            (data_dir / f"{OPENBOT_DB_FILENAME}-wal").write_bytes(b"")

            export_openbot(
                output_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
            )

            skill_dir = cfg_dir / "skills" / "ops-skill"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Ops Skill\n", encoding="utf-8")

            agent_dir = cfg_dir / "agents" / "ops-bot"
            agent_dir.mkdir(parents=True)
            (agent_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "name": "Ops Bot",
                        "title": "Ops",
                        "description": "Linux server ops",
                        "avatarSeed": "ops",
                        "avatarHue": 120,
                        "provider": "claude",
                        "model": "claude-sonnet-4-6",
                        "reasoningEffort": "medium",
                        "notifications": True,
                        "skills": ["ops-skill"],
                        "mcpServers": [],
                        "routines": [],
                        "preferences": {
                            "autoApprove": True,
                            "pinned": True,
                            "apiKeyNames": ["OPS_API_KEY"],
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (agent_dir / "AGENTS.md").write_text("Follow ops runbook.\n", encoding="utf-8")
            (cfg_dir / "vault.json").write_text(
                json.dumps(
                    {
                        "logins": [],
                        "cards": [],
                        "contact_info": [],
                        "api_keys": {"OPS_API_KEY": "secret-ops-value"},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            lchown_calls: list[tuple[Path, int, int]] = []

            def record_lchown(path: os.PathLike[str] | str, uid: int, gid: int) -> None:
                lchown_calls.append((Path(path).resolve(), uid, gid))

            with (
                patch("openbot_setup.filesystem.os.geteuid", return_value=1000),
            ):
                self.assertIsNone(resolve_target_ownership(data_dir))

            with (
                patch("openbot_setup.filesystem.os.geteuid", return_value=0),
                patch.object(
                    Path,
                    "lstat",
                    return_value=SimpleNamespace(st_uid=0, st_gid=0),
                ),
            ):
                self.assertIsNone(resolve_target_ownership(data_dir))

            with (
                patch("openbot_setup.apply.resolve_target_ownership", return_value=(999, 998)),
                patch("openbot_setup.filesystem.os.lchown", side_effect=record_lchown),
            ):
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

            conn = sqlite3.connect(str(data_dir / OPENBOT_DB_FILENAME))
            try:
                rows = conn.execute("SELECT agent_id, agent_json FROM projection_agents").fetchall()
            finally:
                conn.close()
            self.assertEqual(len(rows), 1)
            agent_id, agent_json = rows[0]
            agent_payload = json.loads(agent_json)
            expected_ws = (service_home.resolve() / "OpenBot" / "Agents" / agent_id).resolve()
            self.assertEqual(Path(agent_payload["workspacePath"]).resolve(), expected_ws)
            self.assertTrue((expected_ws / "AGENTS.md").is_file())
            self.assertTrue((expected_ws / ".agents" / "skills" / "ops-skill" / "SKILL.md").is_file())

            self.assertTrue(all((uid, gid) == (999, 998) for _, uid, gid in lchown_calls))
            chowned_paths = {p for p, _, _ in lchown_calls}
            self.assertIn((data_dir / OPENBOT_DB_FILENAME).resolve(), chowned_paths)
            self.assertIn(expected_ws, chowned_paths)
            self.assertIn(expected_ws.parent, chowned_paths)
            self.assertIn(expected_ws.parent.parent, chowned_paths)
            self.assertNotIn(service_home.resolve(), chowned_paths)
            self.assertNotIn(binding_path(cfg_dir).resolve(), chowned_paths)
            self.assertTrue(
                any(
                    p.parent == data_dir.resolve() and p.name.startswith(f".{VAULT_FILENAME}.")
                    for p in chowned_paths
                )
            )
            self.assertTrue(
                any(
                    p.parent == expected_ws and p.name.startswith(".AGENTS.md.")
                    for p in chowned_paths
                )
            )
            self.assertTrue(
                any(
                    p.name == "SKILL.md" and expected_ws in p.parents
                    for p in chowned_paths
                )
            )

            existing_dir = root / "preexisting"
            existing_dir.mkdir()
            nested_new = existing_dir / "a" / "b"
            ensured_calls: list[Path] = []
            with patch(
                "openbot_setup.filesystem.os.lchown",
                side_effect=lambda p, _u, _g: ensured_calls.append(Path(p).resolve()),
            ):
                ensure_directory(nested_new, owner=(999, 998))
            self.assertEqual(
                ensured_calls,
                [(existing_dir / "a").resolve(), nested_new.resolve()],
            )

    def test_apply_preserves_workflow_builder_across_mutations_deletions_and_files(self) -> None:
        password = "apply-wb-preserve-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            wb_ws = data_dir / "workspaces" / WORKFLOW_BUILDER_AGENT_ID
            wb_ws.mkdir(parents=True)
            wb_instructions = "# Workflow builder\n\nCustom builder prompt.\n"
            (wb_ws / "AGENTS.md").write_text(wb_instructions, encoding="utf-8")

            wb_record = {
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
                "threadId": "thr-wb-1",
                "workspacePath": str(wb_ws),
                "preview": "No messages yet",
                "updatedAt": None,
            }
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "INSERT INTO projection_agents VALUES (?, 'thr-wb-1', 'gpt-6-sol', NULL, 0, ?, 1)",
                (WORKFLOW_BUILDER_AGENT_ID, json.dumps(wb_record)),
            )
            conn.execute(
                "UPDATE projection_agents SET sort_order = 1 WHERE agent_id = 'agent-a'"
            )
            conn.execute(
                "UPDATE projection_agents SET sort_order = 2 WHERE agent_id = 'agent-b'"
            )
            conn.commit()
            conn.close()

            (data_dir / APPROVAL_AUTOMATION_FILES[0]).write_text(
                json.dumps(
                    {
                        "version": 3,
                        "defaultAutoApprove": True,
                        "autoApproveOverrides": {WORKFLOW_BUILDER_AGENT_ID: True},
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / AGENT_NOTIFICATION_LEVELS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 2,
                        "members": {
                            "owner": {
                                "server": None,
                                "agents": {WORKFLOW_BUILDER_AGENT_ID: "mute"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            wb_key_dir = data_dir / AGENT_API_KEYS_DIRNAME / WORKFLOW_BUILDER_AGENT_ID
            wb_key_dir.mkdir(parents=True)
            wb_key_file = wb_key_dir / "INTERNAL_KEY"
            wb_key_file.write_text("keep-me\n", encoding="utf-8")

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                sorted(p.name for p in (cfg_dir / "agents").iterdir() if p.is_dir()),
                ["agent-a", "agent-b"],
            )

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["name"] = "Agent A Updated"
            meta_a["preferences"]["autoApprove"] = False
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            shutil.rmtree(cfg_dir / "agents" / "agent-b")
            channels_path = cfg_dir / "channels.json"
            channels_data = json.loads(channels_path.read_text(encoding="utf-8"))
            for ch in channels_data:
                ch["members"] = [m for m in ch["members"] if m != "agent-b"]
                if ch.get("lead") == "agent-b":
                    ch["lead"] = None
            channels_path.write_text(json.dumps(channels_data, indent=2) + "\n", encoding="utf-8")
            settings_path = cfg_dir / "settings.json"
            settings_data = json.loads(settings_path.read_text(encoding="utf-8"))
            settings_data["routineFlows"] = []
            settings_data["routineFlowPositions"] = []
            settings_path.write_text(json.dumps(settings_data, indent=2) + "\n", encoding="utf-8")
            workflows_path = cfg_dir / "workflows.json"
            workflows_path.write_text("[]\n", encoding="utf-8")

            user_wb_dir = cfg_dir / "agents" / "user-workflow-builder"
            user_wb_dir.mkdir(parents=True)
            (user_wb_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "name": "Workflow builder",
                        "title": "User WB",
                        "description": "",
                        "avatarSeed": "user-wb",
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
                            "autoApprove": False,
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            applied = apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertNotIn(
                WORKFLOW_BUILDER_AGENT_ID,
                {op.remote_id for op in applied.operations},
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            try:
                rows = conn.execute(
                    "SELECT agent_id, thread_id, model, updated_at, sort_order, agent_json "
                    "FROM projection_agents ORDER BY sort_order, agent_id"
                ).fetchall()
                event_row = conn.execute(
                    "SELECT payload_json FROM orchestration_events "
                    "WHERE aggregate_type = 'agents' AND event_type = 'agents.replaced' "
                    "ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
            finally:
                conn.close()

            by_id = {row[0]: row for row in rows}
            self.assertIn(WORKFLOW_BUILDER_AGENT_ID, by_id)
            self.assertNotIn("agent-b", by_id)
            self.assertEqual(len(rows), 3)
            self.assertEqual([row[4] for row in rows], [0, 1, 2])
            wb_row = by_id[WORKFLOW_BUILDER_AGENT_ID]
            self.assertEqual(wb_row[1], "thr-wb-1")
            self.assertEqual(wb_row[2], "gpt-6-sol")
            self.assertIsNone(wb_row[3])
            self.assertEqual(json.loads(wb_row[5]), wb_record)

            self.assertIsNotNone(event_row)
            roster_agents = json.loads(event_row[0])["agents"]
            roster_by_id = {a["id"]: a for a in roster_agents}
            self.assertIn(WORKFLOW_BUILDER_AGENT_ID, roster_by_id)
            self.assertEqual(roster_by_id[WORKFLOW_BUILDER_AGENT_ID], wb_record)

            self.assertEqual((wb_ws / "AGENTS.md").read_text(encoding="utf-8"), wb_instructions)
            self.assertTrue(wb_key_file.is_file())

            approvals = json.loads((data_dir / APPROVAL_AUTOMATION_FILES[0]).read_text(encoding="utf-8"))
            self.assertFalse(approvals["defaultAutoApprove"])
            self.assertIs(approvals["autoApproveOverrides"].get(WORKFLOW_BUILDER_AGENT_ID), True)

            notif = json.loads((data_dir / AGENT_NOTIFICATION_LEVELS_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(
                notif["members"]["owner"]["agents"].get(WORKFLOW_BUILDER_AGENT_ID),
                "mute",
            )

            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            for child in list((cfg_dir / "agents").iterdir()):
                if child.is_dir():
                    shutil.rmtree(child)
            channels_path.write_text("[]\n", encoding="utf-8")
            settings_data["sidebarSections"] = []
            settings_path.write_text(json.dumps(settings_data, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            try:
                remaining_rows = conn.execute(
                    "SELECT agent_id, sort_order, agent_json FROM projection_agents"
                ).fetchall()
                latest_event = conn.execute(
                    "SELECT payload_json FROM orchestration_events "
                    "WHERE aggregate_type = 'agents' AND event_type = 'agents.replaced' "
                    "ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(len(remaining_rows), 1)
            self.assertEqual(remaining_rows[0][0], WORKFLOW_BUILDER_AGENT_ID)
            self.assertEqual(remaining_rows[0][1], 0)
            self.assertEqual(json.loads(remaining_rows[0][2]), wb_record)
            self.assertIsNotNone(latest_event)
            self.assertEqual(json.loads(latest_event[0])["agents"], [wb_record])

            guard_agent_dir = cfg_dir / "agents" / "bad-target"
            guard_agent_dir.mkdir(parents=True)
            (guard_agent_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "name": "Bad Target",
                        "title": "Bad Target",
                        "description": "",
                        "avatarSeed": "bad-target",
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
                        "preferences": {"access": "full", "computerUse": True, "autoApprove": True},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            desired_guard = load_desired_state(cfg_dir)
            crafted_plan = Plan(
                openbot_dir=data_dir.as_posix(),
                local_fingerprint="a",
                remote_fingerprint="b",
                bindings=(),
                matches=(),
                operations=(),
                agent_ids=(("bad-target", WORKFLOW_BUILDER_AGENT_ID),),
                channel_ids=(),
                mcp_ids=(),
                workflow_ids=(),
            )
            with self.assertRaises(ApplyError):
                apply_database_changes(
                    data_dir / OPENBOT_DB_FILENAME,
                    desired_guard,
                    crafted_plan,
                )

    def test_property_workflow_builder_invariant_across_random_agent_mutations(self) -> None:
        rng = random.Random(20261212)
        password = "prop-wb-password"
        for trial in range(12):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                data_dir = root / "openbot-data"
                data_dir.mkdir()
                db_path = data_dir / OPENBOT_DB_FILENAME
                create_empty_v73_db(db_path)

                wb_ws = data_dir / "workspaces" / WORKFLOW_BUILDER_AGENT_ID
                wb_ws.mkdir(parents=True)
                wb_prompt = f"# Workflow builder\nTrial {trial}\n"
                (wb_ws / "AGENTS.md").write_text(wb_prompt, encoding="utf-8")

                wb_updated_at = None if trial % 2 == 0 else f"2026-12-11T0{trial % 9}:00:00Z"
                wb_thread_id = None if trial % 3 == 0 else f"thr-wb-{trial}"
                wb_model = rng.choice(["gpt-6-luna", "gpt-6-sol", "claude-sonnet-4-6"])
                wb_record = {
                    "id": WORKFLOW_BUILDER_AGENT_ID,
                    "name": "Workflow builder",
                    "title": "Workflow builder",
                    "description": "",
                    "avatarSeed": WORKFLOW_BUILDER_AGENT_ID,
                    "avatarHue": None,
                    "avatarUrl": None,
                    "provider": "codex",
                    "model": wb_model,
                    "reasoningEffort": rng.choice(["low", "medium", "high"]),
                    "notifications": False,
                    "access": "full",
                    "computerUse": False,
                    "memory": False,
                    "threadId": wb_thread_id,
                    "workspacePath": str(wb_ws),
                    "preview": "No messages yet",
                    "updatedAt": wb_updated_at,
                }

                initial_count = rng.randint(0, 3)
                initial_rows: list[tuple[str, str | None, str, str | None, dict[str, Any]]] = []
                for idx in range(initial_count):
                    aid = f"agent-init-{trial}-{idx}"
                    ws = data_dir / "workspaces" / aid
                    ws.mkdir(parents=True)
                    rec = {
                        "id": aid,
                        "name": f"Agent {idx}",
                        "title": f"Title {idx}",
                        "description": "",
                        "avatarSeed": f"seed-{idx}",
                        "avatarHue": None,
                        "avatarUrl": None,
                        "provider": "codex",
                        "model": "gpt-6-luna",
                        "reasoningEffort": "low",
                        "notifications": True,
                        "access": "full",
                        "computerUse": True,
                        "threadId": None,
                        "workspacePath": str(ws),
                        "preview": "No messages yet",
                        "updatedAt": "2026-12-10T00:00:00Z",
                    }
                    initial_rows.append((aid, None, "gpt-6-luna", "2026-12-10T00:00:00Z", rec))

                wb_pos = rng.randint(0, len(initial_rows))
                initial_rows.insert(
                    wb_pos,
                    (WORKFLOW_BUILDER_AGENT_ID, wb_thread_id, wb_model, wb_updated_at, wb_record),
                )

                conn = sqlite3.connect(db_path)
                for order_idx, (aid, tid, mdl, upd, rec) in enumerate(initial_rows):
                    conn.execute(
                        "INSERT INTO projection_agents VALUES (?, ?, ?, ?, ?, ?, 1)",
                        (aid, tid, mdl, upd, order_idx, json.dumps(rec)),
                    )
                conn.commit()
                conn.close()

                cfg_dir = root / "repo-cfg"
                cfg_dir.mkdir()
                exp = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertNotIn(
                    WORKFLOW_BUILDER_AGENT_ID,
                    {b.remote_id for b in exp.snapshot.bindings},
                )
                self.assertEqual(len(exp.snapshot.agents), initial_count)

                existing_keys = sorted(p.name for p in (cfg_dir / "agents").iterdir() if p.is_dir())
                for key in existing_keys:
                    action = rng.choice(["keep", "update", "delete"])
                    agent_dir = cfg_dir / "agents" / key
                    if action == "delete":
                        shutil.rmtree(agent_dir)
                    elif action == "update":
                        meta_path = agent_dir / "metadata.json"
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        meta["description"] = f"mutated-{trial}-{key}"
                        meta["preferences"]["autoApprove"] = rng.choice([True, False])
                        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

                add_count = rng.randint(0, 2)
                for add_idx in range(add_count):
                    new_key = f"added-{trial}-{add_idx}"
                    new_dir = cfg_dir / "agents" / new_key
                    new_dir.mkdir(parents=True)
                    use_same_name = add_idx == 0 and trial % 3 == 1
                    new_name = "Workflow builder" if use_same_name else f"Added {trial} {add_idx}"
                    (new_dir / "metadata.json").write_text(
                        json.dumps(
                            {
                                "name": new_name,
                                "title": new_name,
                                "description": "",
                                "avatarSeed": new_key,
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
                                    "autoApprove": rng.choice([True, False]),
                                },
                            },
                            indent=2,
                        )
                        + "\n",
                        encoding="utf-8",
                    )

                plan_before = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertNotIn(
                    WORKFLOW_BUILDER_AGENT_ID,
                    {op.remote_id for op in plan_before.operations},
                )

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                conn = sqlite3.connect(db_path)
                try:
                    after_rows = conn.execute(
                        "SELECT agent_id, thread_id, model, updated_at, sort_order, agent_json "
                        "FROM projection_agents ORDER BY sort_order, agent_id"
                    ).fetchall()
                    after_event = conn.execute(
                        "SELECT payload_json FROM orchestration_events "
                        "WHERE aggregate_type = 'agents' AND event_type = 'agents.replaced' "
                        "ORDER BY sequence DESC LIMIT 1"
                    ).fetchone()
                finally:
                    conn.close()

                after_by_id = {row[0]: row for row in after_rows}
                self.assertIn(WORKFLOW_BUILDER_AGENT_ID, after_by_id)
                self.assertEqual([row[4] for row in after_rows], list(range(len(after_rows))))
                wb_after = after_by_id[WORKFLOW_BUILDER_AGENT_ID]
                self.assertEqual(wb_after[1], wb_thread_id)
                self.assertEqual(wb_after[2], wb_model)
                self.assertEqual(wb_after[3], wb_updated_at)
                self.assertEqual(json.loads(wb_after[5]), wb_record)
                self.assertEqual((wb_ws / "AGENTS.md").read_text(encoding="utf-8"), wb_prompt)
                if after_event is not None:
                    event_by_id = {a["id"]: a for a in json.loads(after_event[0])["agents"]}
                    self.assertEqual(event_by_id.get(WORKFLOW_BUILDER_AGENT_ID), wb_record)

                plan_after = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(plan_after.operations, ())

    def test_apply_complete_message_prints_linux_start_guidance_when_mutated(self) -> None:
        linux_mutated = _apply_complete_message(0, 1, 0, platform="linux")
        self.assertEqual(
            linux_mutated,
            "Apply complete! Resources: 0 added, 1 changed, 0 destroyed.\n"
            "Start OpenBot on Linux again:\n"
            "  sudo openbot start && sudo systemctl start openbot",
        )

        linux_noop = _apply_complete_message(0, 0, 0, platform="linux")
        self.assertEqual(
            linux_noop,
            "Apply complete! Resources: 0 added, 0 changed, 0 destroyed.",
        )

        darwin_mutated = _apply_complete_message(1, 0, 0, platform="darwin")
        self.assertEqual(
            darwin_mutated,
            "Apply complete! Resources: 1 added, 0 changed, 0 destroyed.",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            obk1_key = b"\x2a" * 32
            (data_dir / SECRET_STORAGE_KEY_FILENAME).write_text(
                base64.b64encode(obk1_key).decode("ascii") + "\n",
                encoding="utf-8",
            )
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_obk1_base64(s, obk1_key))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir)

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["title"] = "Linux Hint Title"
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            stdout_linux = io.StringIO()
            with (
                patch("openbot_setup.cli.sys.platform", "linux"),
                patch("sys.stdout", stdout_linux),
            ):
                rc = cli_main(
                    [
                        "apply",
                        "--dir",
                        str(cfg_dir),
                        "--openbot-dir",
                        str(data_dir),
                        "--auto-approve",
                        "--no-color",
                    ]
                )
            self.assertEqual(rc, 0)
            out_linux = stdout_linux.getvalue()
            self.assertIn("Apply complete! Resources: 0 added, 1 changed, 0 destroyed.", out_linux)
            self.assertIn(
                "Start OpenBot on Linux again:\n  sudo openbot start && sudo systemctl start openbot\n",
                out_linux,
            )

            stdout_noop = io.StringIO()
            with (
                patch("openbot_setup.cli.sys.platform", "linux"),
                patch("sys.stdout", stdout_noop),
            ):
                rc_noop = cli_main(
                    [
                        "apply",
                        "--dir",
                        str(cfg_dir),
                        "--openbot-dir",
                        str(data_dir),
                        "--auto-approve",
                        "--no-color",
                    ]
                )
            self.assertEqual(rc_noop, 0)
            self.assertNotIn("sudo openbot start", stdout_noop.getvalue())
            self.assertNotIn("sudo systemctl start openbot", stdout_noop.getvalue())

    def test_apply_preserves_local_unmanaged_routines_flows_positions_and_guards_collisions(self) -> None:
        password = "apply-once-preserve-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-paused-auto', 'agent-a', 'Local Completion Callback', 'Manual local completion event only', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-paused-auto', 'r-paused-auto', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-paused-other-owner', 'agent-b', 'Paused On B', 'Owned by B', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-paused-other-owner', 'r-paused-other-owner', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-once-pending', 'agent-a', 'Once Pending', 'Remind me', 1, 'Asia/Seoul', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-once-pending', 'r-once-pending', '{\"kind\":\"once\",\"date\":\"2026-12-25\",\"time\":\"09:00\"}', '2026-12-25T00:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-once-done', 'agent-a', 'Once Done', 'Already ran', 0, 'Asia/Seoul', '2026-12-05T01:00:00Z', '2026-12-06T00:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-once-done', 'r-once-done', '{\"kind\":\"once\",\"date\":\"2026-12-06\",\"time\":\"09:00\"}', '2026-12-06T00:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T00:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-paused-auto', 'r-paused-auto', 'agent-a', 'agent-b', 'preserve paused auto link', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-once', 'r-once-pending', 'agent-a', 'agent-b', 'preserve once link', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-webhook', 'r-webhook-only', 'agent-a', 'agent-b', 'preserve webhook link', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-paused-auto', 210.0, 320.0, '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-once-pending', 310.0, 420.0, '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_positions VALUES ('agent-a', 'routine:r-webhook-only', 510.0, 620.0, '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO projection_channels VALUES ('ch-2', ?)",
                (
                    json.dumps(
                        {
                            "id": "ch-2",
                            "name": "ops",
                            "title": "",
                            "instructions": "",
                            "members": [{"agentId": "agent-b"}],
                            "leadAgentId": "agent-b",
                            "archived": False,
                            "revision": 1,
                            "createdAt": "2026-12-05T01:00:00Z",
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-paused-keep', 'ch-1', 'Channel Paused Keep', 'Keep paused', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-paused-keep', 'cr-paused-keep', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-paused-other-ch', 'ch-2', 'Channel 2 Paused', 'Owned by ch-2', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-paused-other-ch', 'cr-paused-other-ch', '{\"kind\":\"daily\",\"time\":\"12:00\"}', '2026-12-06T12:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-once-pending', 'ch-1', 'Channel Once Pending', 'Once', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-once-pending', 'cr-once-pending', '{\"kind\":\"once\",\"date\":\"2026-12-25\",\"time\":\"10:00\"}', '2026-12-25T10:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-once-done', 'ch-1', 'Channel Once Done', 'Done', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T10:00:00Z', 1, 'wait', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-once-done', 'cr-once-done', '{\"kind\":\"once\",\"date\":\"2026-12-06\",\"time\":\"10:00\"}', '2026-12-06T10:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T10:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-webhook-only', 'ch-1', 'Channel Webhook', 'Webhook', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.commit()
            conn.close()

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            self.assertEqual(
                [(r["key"], r["active"]) for r in meta_a["routines"]],
                [("r-daily", True)],
            )
            meta_a["routines"] = [
                {
                    "key": "r-new-active",
                    "name": "New Active",
                    "instruction": "Run weekdays",
                    "active": True,
                    "timezone": "UTC",
                    "schedule": {"kind": "weekdays", "time": "08:30"},
                    "limitPolicy": "wait",
                    "missedPolicy": "skip",
                    "runIn": "thread",
                },
            ]
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            channels_path = cfg_dir / "channels.json"
            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            self.assertEqual(
                [(r["key"], r["active"]) for r in channels[0]["routines"]],
                [("cr-1", True)],
            )
            channels[0]["routines"] = [
                {
                    "key": "cr-new-active",
                    "name": "Channel Active",
                    "instruction": "Daily channel job",
                    "active": True,
                    "timezone": "UTC",
                    "schedule": {"kind": "daily", "time": "18:00"},
                    "limitPolicy": "wait",
                    "missedPolicy": "skip",
                },
            ]
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

            settings_path = cfg_dir / "settings.json"
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            settings["routineFlows"] = [
                {
                    "routineKey": "r-new-active",
                    "fromAgentKey": "agent-a",
                    "toAgentKey": "agent-b",
                    "instruction": "managed handoff",
                }
            ]
            settings["routineFlowPositions"] = [
                {"agentKey": "agent-a", "nodeKey": "routine:r-new-active", "x": 15.0, "y": 25.0}
            ]
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            try:
                agent_rows = {
                    row[0]: (row[1], row[2], row[3])
                    for row in conn.execute(
                        "SELECT routine_id, active, name, updated_at FROM projection_agent_routines"
                    ).fetchall()
                }
                agent_triggers = {
                    row[0]: (row[1], row[2], row[3])
                    for row in conn.execute(
                        "SELECT routine_id, trigger_id, schedule_json, next_run_at FROM projection_routine_triggers"
                    ).fetchall()
                }
                channel_rows = {
                    row[0]: (row[1], row[2], row[3])
                    for row in conn.execute(
                        "SELECT routine_id, active, name, updated_at FROM projection_channel_routines"
                    ).fetchall()
                }
                channel_triggers = {
                    row[0]: (row[1], row[2], row[3])
                    for row in conn.execute(
                        "SELECT routine_id, trigger_id, schedule_json, next_run_at FROM projection_channel_routine_triggers"
                    ).fetchall()
                }
                flow_links = {
                    row[0]: (row[1], row[2], row[3])
                    for row in conn.execute(
                        "SELECT routine_id, from_agent_id, to_agent_id, instruction FROM routine_flow_links"
                    ).fetchall()
                }
                flow_positions = {
                    (row[0], row[1]): (row[2], row[3])
                    for row in conn.execute(
                        "SELECT canvas_agent_id, node_key, x, y FROM routine_flow_positions"
                    ).fetchall()
                }
            finally:
                conn.close()

            self.assertNotIn("r-daily", agent_rows)
            self.assertEqual(agent_rows["r-new-active"][0], 1)
            self.assertEqual(agent_rows["r-paused-auto"], (0, "Local Completion Callback", "2026-12-05T02:00:00Z"))
            self.assertEqual(agent_rows["r-once-pending"], (1, "Once Pending", "2026-12-05T02:00:00Z"))
            self.assertEqual(agent_rows["r-once-done"], (0, "Once Done", "2026-12-06T00:00:00Z"))
            self.assertEqual(agent_rows["r-webhook-only"][0], 1)
            self.assertEqual(
                agent_triggers["r-paused-auto"],
                ("t-paused-auto", '{"kind":"daily","time":"09:00"}', "2026-12-06T09:00:00Z"),
            )
            self.assertEqual(
                agent_triggers["r-once-pending"],
                ("t-once-pending", '{"kind":"once","date":"2026-12-25","time":"09:00"}', "2026-12-25T00:00:00Z"),
            )
            self.assertEqual(
                agent_triggers["r-once-done"],
                ("t-once-done", '{"kind":"once","date":"2026-12-06","time":"09:00"}', "2026-12-06T00:00:00Z"),
            )

            self.assertNotIn("cr-1", channel_rows)
            self.assertEqual(channel_rows["cr-new-active"][0], 1)
            self.assertEqual(channel_rows["cr-paused-keep"], (0, "Channel Paused Keep", "2026-12-05T02:00:00Z"))
            self.assertEqual(channel_rows["cr-once-pending"], (1, "Channel Once Pending", "2026-12-05T02:00:00Z"))
            self.assertEqual(channel_rows["cr-once-done"], (0, "Channel Once Done", "2026-12-06T10:00:00Z"))
            self.assertEqual(channel_rows["cr-webhook-only"][0], 1)
            self.assertEqual(
                channel_triggers["cr-paused-keep"],
                ("ct-paused-keep", '{"kind":"daily","time":"09:00"}', "2026-12-06T09:00:00Z"),
            )
            self.assertEqual(
                channel_triggers["cr-once-pending"],
                ("ct-once-pending", '{"kind":"once","date":"2026-12-25","time":"10:00"}', "2026-12-25T10:00:00Z"),
            )

            self.assertEqual(
                flow_links,
                {
                    "r-new-active": ("agent-a", "agent-b", "managed handoff"),
                    "r-paused-auto": ("agent-a", "agent-b", "preserve paused auto link"),
                    "r-once-pending": ("agent-a", "agent-b", "preserve once link"),
                    "r-webhook-only": ("agent-a", "agent-b", "preserve webhook link"),
                },
            )
            self.assertEqual(
                flow_positions,
                {
                    ("agent-a", "routine:r-new-active"): (15.0, 25.0),
                    ("agent-a", "routine:r-paused-auto"): (210.0, 320.0),
                    ("agent-a", "routine:r-once-pending"): (310.0, 420.0),
                    ("agent-a", "routine:r-webhook-only"): (510.0, 620.0),
                },
            )

            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            exp_after = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertFalse(exp_after.changed)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("UPDATE projection_agent_routines SET active = 0 WHERE routine_id = 'r-new-active'")
            conn.execute("UPDATE projection_channel_routines SET active = 0 WHERE routine_id = 'cr-new-active'")
            conn.commit()
            conn.close()

            reclaim_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                [(op.resource_type, op.key, op.action) for op in reclaim_plan.operations],
                [
                    ("agent", "agent-a", "update"),
                    ("channel", "ch-1", "update"),
                    ("settings", "settings", "update"),
                ],
            )
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            try:
                reclaimed_agent = conn.execute(
                    "SELECT active FROM projection_agent_routines WHERE routine_id = 'r-new-active'"
                ).fetchone()
                reclaimed_channel = conn.execute(
                    "SELECT active FROM projection_channel_routines WHERE routine_id = 'cr-new-active'"
                ).fetchone()
                preserved_auto = conn.execute(
                    "SELECT active, name FROM projection_agent_routines WHERE routine_id = 'r-paused-auto'"
                ).fetchone()
                preserved_ch_paused = conn.execute(
                    "SELECT active, name FROM projection_channel_routines WHERE routine_id = 'cr-paused-keep'"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(reclaimed_agent, (1,))
            self.assertEqual(reclaimed_channel, (1,))
            self.assertEqual(preserved_auto, (0, "Local Completion Callback"))
            self.assertEqual(preserved_ch_paused, (0, "Channel Paused Keep"))

            for colliding_key in ("r-once-pending", "r-webhook-only", "r-paused-other-owner"):
                meta_a_collision = copy.deepcopy(meta_a)
                meta_a_collision["routines"].append(
                    {
                        "key": colliding_key,
                        "name": "Colliding Recurring",
                        "instruction": "Should fail",
                        "active": True,
                        "timezone": "UTC",
                        "schedule": {"kind": "daily", "time": "09:00"},
                        "limitPolicy": "wait",
                        "missedPolicy": "skip",
                        "runIn": "chat",
                    }
                )
                meta_a_path.write_text(json.dumps(meta_a_collision, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(ApplyError) as collision_ctx:
                    apply_openbot(
                        config_dir=cfg_dir,
                        openbot_data_dir=data_dir,
                        vault_key=password,
                        auto_approve=True,
                        output_stream=io.StringIO(),
                        error_stream=io.StringIO(),
                    )
                self.assertIn("collides with an unmanaged OpenBot routine", str(collision_ctx.exception))
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            for colliding_ch_key in ("cr-once-pending", "cr-webhook-only", "cr-paused-other-ch"):
                channels_collision = copy.deepcopy(channels)
                channels_collision[0]["routines"].append(
                    {
                        "key": colliding_ch_key,
                        "name": "Colliding Channel Recurring",
                        "instruction": "Should fail",
                        "active": True,
                        "timezone": "UTC",
                        "schedule": {"kind": "daily", "time": "09:00"},
                        "limitPolicy": "wait",
                        "missedPolicy": "skip",
                    }
                )
                channels_path.write_text(json.dumps(channels_collision, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(ApplyError) as ch_collision_ctx:
                    apply_openbot(
                        config_dir=cfg_dir,
                        openbot_data_dir=data_dir,
                        vault_key=password,
                        auto_approve=True,
                        output_stream=io.StringIO(),
                        error_stream=io.StringIO(),
                    )
                self.assertIn("collides with an unmanaged OpenBot routine", str(ch_collision_ctx.exception))
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            try:
                still_once_agent = conn.execute(
                    "SELECT name, active FROM projection_agent_routines WHERE routine_id = 'r-once-pending'"
                ).fetchone()
                still_other_agent = conn.execute(
                    "SELECT agent_id, name, active FROM projection_agent_routines WHERE routine_id = 'r-paused-other-owner'"
                ).fetchone()
                still_paused_agent = conn.execute(
                    "SELECT name, active FROM projection_agent_routines WHERE routine_id = 'r-paused-auto'"
                ).fetchone()
                still_once_channel = conn.execute(
                    "SELECT name, active FROM projection_channel_routines WHERE routine_id = 'cr-once-pending'"
                ).fetchone()
                still_other_channel = conn.execute(
                    "SELECT channel_id, name, active FROM projection_channel_routines WHERE routine_id = 'cr-paused-other-ch'"
                ).fetchone()
                still_paused_channel = conn.execute(
                    "SELECT name, active FROM projection_channel_routines WHERE routine_id = 'cr-paused-keep'"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(still_once_agent, ("Once Pending", 1))
            self.assertEqual(still_other_agent, ("agent-b", "Paused On B", 0))
            self.assertEqual(still_paused_agent, ("Local Completion Callback", 0))
            self.assertEqual(still_once_channel, ("Channel Once Pending", 1))
            self.assertEqual(still_other_channel, ("ch-2", "Channel 2 Paused", 0))
            self.assertEqual(still_paused_channel, ("Channel Paused Keep", 0))

            valid_desired = load_desired_state(cfg_dir)
            valid_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            bad_agent_entries = copy.deepcopy(list(valid_desired.agents))
            bad_agent_entries[0]["routines"].append(
                {
                    "key": "r-direct-inactive",
                    "name": "Direct Inactive",
                    "instruction": "Should fail",
                    "active": False,
                    "timezone": "UTC",
                    "schedule": {"kind": "daily", "time": "09:00"},
                }
            )
            with self.assertRaises(ApplyError) as direct_agent_ctx:
                apply_database_changes(
                    data_dir / OPENBOT_DB_FILENAME,
                    DesiredState(
                        agents=tuple(bad_agent_entries),
                        channels=valid_desired.channels,
                        mcp=valid_desired.mcp,
                        workflows=valid_desired.workflows,
                        settings=valid_desired.settings,
                        server=valid_desired.server,
                        vault=valid_desired.vault,
                        fingerprint=valid_desired.fingerprint,
                    ),
                    valid_plan,
                )
            self.assertIn("inactive routines are not managed by openbot-setup", str(direct_agent_ctx.exception))

            bad_channel_entries = copy.deepcopy(list(valid_desired.channels))
            bad_channel_entries[0]["routines"].append(
                {
                    "key": "cr-direct-inactive",
                    "name": "Channel Direct Inactive",
                    "instruction": "Should fail",
                    "active": False,
                    "timezone": "UTC",
                    "schedule": {"kind": "daily", "time": "09:00"},
                }
            )
            with self.assertRaises(ApplyError) as direct_channel_ctx:
                apply_database_changes(
                    data_dir / OPENBOT_DB_FILENAME,
                    DesiredState(
                        agents=valid_desired.agents,
                        channels=tuple(bad_channel_entries),
                        mcp=valid_desired.mcp,
                        workflows=valid_desired.workflows,
                        settings=valid_desired.settings,
                        server=valid_desired.server,
                        vault=valid_desired.vault,
                        fingerprint=valid_desired.fingerprint,
                    ),
                    valid_plan,
                )
            self.assertIn("inactive routines are not managed by openbot-setup", str(direct_channel_ctx.exception))

    def test_property_unmanaged_one_time_and_inactive_routines_preserved_across_random_mutations(self) -> None:
        rng = random.Random(20261217)
        password = "prop-once-preserve-pw"
        recurring_schedules = (
            {"kind": "hourly", "minute": 15},
            {"kind": "daily", "time": "09:00"},
            {"kind": "weekdays", "time": "10:30"},
            {"kind": "weekly", "weekday": 2, "time": "14:00"},
            {"kind": "monthly", "day": 15, "time": "08:00"},
            {"kind": "custom", "expression": "0 */2 * * *"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            expected_agent_once: dict[str, tuple[int, str, str]] = {}
            expected_agent_paused: dict[str, tuple[int, str, str, str]] = {}
            expected_channel_once: dict[str, tuple[int, str, str]] = {}
            expected_channel_paused: dict[str, tuple[int, str, str, str]] = {}
            expected_unmanaged_links: dict[str, tuple[str, str, str]] = {}
            expected_unmanaged_positions: dict[tuple[str, str], tuple[float, float]] = {}

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("PRAGMA foreign_keys = ON")
            for idx in range(4):
                rid = f"local-a-once-{idx}"
                active = idx % 2
                sched = json.dumps({"kind": "once", "date": f"2026-12-{10 + idx:02d}", "time": "09:00"})
                next_run = f"2026-12-{10 + idx:02d}T09:00:00Z"
                conn.execute(
                    "INSERT INTO projection_agent_routines VALUES (?, 'agent-a', ?, 'Once', ?, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once', 'chat')",
                    (rid, f"Local Once {idx}", active),
                )
                conn.execute(
                    "INSERT INTO projection_routine_triggers VALUES (?, ?, ?, ?, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                    (f"t-{rid}", rid, sched, next_run),
                )
                expected_agent_once[rid] = (active, sched, next_run)
                if idx < 2:
                    conn.execute(
                        "INSERT INTO routine_flow_links VALUES (?, ?, 'agent-a', 'agent-b', ?, '2026-12-05T01:00:00Z')",
                        (f"link-{rid}", rid, f"once-handoff-{idx}"),
                    )
                    expected_unmanaged_links[rid] = ("agent-a", "agent-b", f"once-handoff-{idx}")
                    conn.execute(
                        "INSERT INTO routine_flow_positions VALUES ('agent-a', ?, ?, ?, '2026-12-05T01:00:00Z')",
                        (f"routine:{rid}", float(100 + idx), float(200 + idx)),
                    )
                    expected_unmanaged_positions[("agent-a", f"routine:{rid}")] = (float(100 + idx), float(200 + idx))

            for idx in range(3):
                rid = f"local-a-paused-{idx}"
                sched = json.dumps(recurring_schedules[idx % len(recurring_schedules)])
                next_run = f"2026-12-{15 + idx:02d}T09:00:00Z"
                name = f"Local Paused Auto {idx}"
                conn.execute(
                    "INSERT INTO projection_agent_routines VALUES (?, 'agent-a', ?, 'Manual callback', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')",
                    (rid, name),
                )
                conn.execute(
                    "INSERT INTO projection_routine_triggers VALUES (?, ?, ?, ?, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                    (f"t-{rid}", rid, sched, next_run),
                )
                expected_agent_paused[rid] = (0, name, sched, next_run)
                if idx < 2:
                    conn.execute(
                        "INSERT INTO routine_flow_links VALUES (?, ?, 'agent-a', 'agent-b', ?, '2026-12-05T01:00:00Z')",
                        (f"link-{rid}", rid, f"paused-handoff-{idx}"),
                    )
                    expected_unmanaged_links[rid] = ("agent-a", "agent-b", f"paused-handoff-{idx}")
                    conn.execute(
                        "INSERT INTO routine_flow_positions VALUES ('agent-a', ?, ?, ?, '2026-12-05T01:00:00Z')",
                        (f"routine:{rid}", float(300 + idx), float(400 + idx)),
                    )
                    expected_unmanaged_positions[("agent-a", f"routine:{rid}")] = (float(300 + idx), float(400 + idx))

            for idx in range(3):
                crid = f"local-c-once-{idx}"
                active = idx % 2
                sched = json.dumps({"kind": "once", "date": f"2026-12-{20 + idx:02d}", "time": "11:00"})
                next_run = f"2026-12-{20 + idx:02d}T11:00:00Z"
                conn.execute(
                    "INSERT INTO projection_channel_routines VALUES (?, 'ch-1', ?, 'Once', ?, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once')",
                    (crid, f"Channel Once {idx}", active),
                )
                conn.execute(
                    "INSERT INTO projection_channel_routine_triggers VALUES (?, ?, ?, ?, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                    (f"ct-{crid}", crid, sched, next_run),
                )
                expected_channel_once[crid] = (active, sched, next_run)

            for idx in range(2):
                crid = f"local-c-paused-{idx}"
                sched = json.dumps(recurring_schedules[(idx + 1) % len(recurring_schedules)])
                next_run = f"2026-12-{24 + idx:02d}T11:00:00Z"
                name = f"Channel Paused {idx}"
                conn.execute(
                    "INSERT INTO projection_channel_routines VALUES (?, 'ch-1', ?, 'Paused', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')",
                    (crid, name),
                )
                conn.execute(
                    "INSERT INTO projection_channel_routine_triggers VALUES (?, ?, ?, ?, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                    (f"ct-{crid}", crid, sched, next_run),
                )
                expected_channel_paused[crid] = (0, name, sched, next_run)
            conn.commit()
            conn.close()

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            channels_path = cfg_dir / "channels.json"
            settings_path = cfg_dir / "settings.json"
            agent_pool = ["r-p1", "r-p2", "r-p3", "r-p4"]
            channel_pool = ["cr-p1", "cr-p2", "cr-p3"]

            for step in range(15):
                meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
                chosen_agent_keys = rng.sample(agent_pool, rng.randint(0, len(agent_pool)))
                meta_a["routines"] = [
                    {
                        "key": rk,
                        "name": f"Agent Recurring {rk} {step}",
                        "instruction": f"Do {rk}",
                        "active": True,
                        "timezone": "UTC",
                        "schedule": copy.deepcopy(rng.choice(recurring_schedules)),
                        "limitPolicy": rng.choice(("wait", "skip")),
                        "missedPolicy": rng.choice(("skip", "run-once")),
                        "runIn": rng.choice(("chat", "thread")),
                    }
                    for rk in chosen_agent_keys
                ]
                meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

                channels = json.loads(channels_path.read_text(encoding="utf-8"))
                chosen_ch_keys = rng.sample(channel_pool, rng.randint(0, len(channel_pool)))
                channels[0]["routines"] = [
                    {
                        "key": crk,
                        "name": f"Channel Recurring {crk} {step}",
                        "instruction": f"Check {crk}",
                        "active": True,
                        "timezone": "UTC",
                        "schedule": copy.deepcopy(rng.choice(recurring_schedules)),
                        "limitPolicy": rng.choice(("wait", "skip")),
                        "missedPolicy": rng.choice(("skip", "run-once")),
                    }
                    for crk in chosen_ch_keys
                ]
                channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

                settings = json.loads(settings_path.read_text(encoding="utf-8"))
                settings["routineFlows"] = [
                    {
                        "routineKey": rk,
                        "fromAgentKey": "agent-a",
                        "toAgentKey": "agent-b",
                        "instruction": f"flow {step}",
                    }
                    for rk in chosen_agent_keys
                    if rng.random() < 0.5
                ]
                settings["routineFlowPositions"] = [
                    {"agentKey": "agent-a", "nodeKey": f"routine:{rk}", "x": float(step), "y": 5.0}
                    for rk in chosen_agent_keys
                    if rng.random() < 0.5
                ]
                settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
                try:
                    toggled_id = f"local-a-once-{step % 4}"
                    new_active = 0 if expected_agent_once[toggled_id][0] == 1 else 1
                    conn.execute(
                        "UPDATE projection_agent_routines SET active = ? WHERE routine_id = ?",
                        (new_active, toggled_id),
                    )
                    expected_agent_once[toggled_id] = (
                        new_active,
                        expected_agent_once[toggled_id][1],
                        expected_agent_once[toggled_id][2],
                    )
                    mutated_paused = f"local-a-paused-{step % 3}"
                    new_paused_name = f"Local Paused Auto {step}"
                    conn.execute(
                        "UPDATE projection_agent_routines SET name = ? WHERE routine_id = ?",
                        (new_paused_name, mutated_paused),
                    )
                    expected_agent_paused[mutated_paused] = (
                        0,
                        new_paused_name,
                        expected_agent_paused[mutated_paused][2],
                        expected_agent_paused[mutated_paused][3],
                    )
                    conn.commit()

                    db_agent_once = {
                        row[0]: (row[1], row[2], row[3])
                        for row in conn.execute(
                            """
                            SELECT r.routine_id, r.active, t.schedule_json, t.next_run_at
                            FROM projection_agent_routines r
                            INNER JOIN projection_routine_triggers t ON t.routine_id = r.routine_id
                            WHERE json_extract(t.schedule_json, '$.kind') = 'once'
                            """
                        ).fetchall()
                    }
                    db_agent_paused = {
                        row[0]: (row[1], row[2], row[3], row[4])
                        for row in conn.execute(
                            """
                            SELECT r.routine_id, r.active, r.name, t.schedule_json, t.next_run_at
                            FROM projection_agent_routines r
                            INNER JOIN projection_routine_triggers t ON t.routine_id = r.routine_id
                            WHERE r.active = 0 AND json_extract(t.schedule_json, '$.kind') <> 'once'
                            """
                        ).fetchall()
                    }
                    db_channel_once = {
                        row[0]: (row[1], row[2], row[3])
                        for row in conn.execute(
                            """
                            SELECT r.routine_id, r.active, t.schedule_json, t.next_run_at
                            FROM projection_channel_routines r
                            INNER JOIN projection_channel_routine_triggers t ON t.routine_id = r.routine_id
                            WHERE json_extract(t.schedule_json, '$.kind') = 'once'
                            """
                        ).fetchall()
                    }
                    db_channel_paused = {
                        row[0]: (row[1], row[2], row[3], row[4])
                        for row in conn.execute(
                            """
                            SELECT r.routine_id, r.active, r.name, t.schedule_json, t.next_run_at
                            FROM projection_channel_routines r
                            INNER JOIN projection_channel_routine_triggers t ON t.routine_id = r.routine_id
                            WHERE r.active = 0 AND json_extract(t.schedule_json, '$.kind') <> 'once'
                            """
                        ).fetchall()
                    }
                    db_unmanaged_links = {
                        row[0]: (row[1], row[2], row[3])
                        for row in conn.execute(
                            "SELECT routine_id, from_agent_id, to_agent_id, instruction FROM routine_flow_links WHERE routine_id LIKE 'local-a-%'"
                        ).fetchall()
                    }
                    db_unmanaged_positions = {
                        (row[0], row[1]): (row[2], row[3])
                        for row in conn.execute(
                            "SELECT canvas_agent_id, node_key, x, y FROM routine_flow_positions WHERE node_key LIKE 'routine:local-a-%'"
                        ).fetchall()
                    }
                finally:
                    conn.close()

                self.assertEqual(db_agent_once, expected_agent_once)
                self.assertEqual(db_agent_paused, expected_agent_paused)
                self.assertEqual(db_channel_once, expected_channel_once)
                self.assertEqual(db_channel_paused, expected_channel_paused)
                self.assertEqual(db_unmanaged_links, expected_unmanaged_links)
                self.assertEqual(db_unmanaged_positions, expected_unmanaged_positions)

                self.assertEqual(
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                    (),
                )
                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                re_meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
                re_channels = json.loads(channels_path.read_text(encoding="utf-8"))
                self.assertNotIn("oneTimeRoutines", re_meta_a)
                self.assertNotIn("oneTimeRoutines", re_channels[0])
                self.assertEqual(
                    sorted((r["key"], r["active"]) for r in re_meta_a["routines"]),
                    sorted((r["key"], r["active"]) for r in meta_a["routines"]),
                )
                self.assertEqual(
                    sorted((r["key"], r["active"]) for r in re_channels[0]["routines"]),
                    sorted((r["key"], r["active"]) for r in channels[0]["routines"]),
                )
                self.assertTrue(
                    all(r["active"] is True and r["schedule"]["kind"] != "once" for r in re_meta_a["routines"])
                )
                self.assertTrue(
                    all(r["active"] is True and r["schedule"]["kind"] != "once" for r in re_channels[0]["routines"])
                )

    def test_apply_from_failed_over_export_sets_default_model_on_fresh_db(self) -> None:
        password = "apply-failover-fresh-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "src-data"
            src_dir.mkdir()
            _seed_full_openbot_dir(src_dir, lambda s: _encrypt_host_secret(s, password))
            src_db = src_dir / OPENBOT_DB_FILENAME
            conn = sqlite3.connect(src_db)
            agent_a = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'").fetchone()[0]
            )
            agent_a.update(
                {
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "fastMode": False,
                    "providerAccountId": "backup-acct",
                    "pinnedAccountId": "backup-acct",
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "codex-pooler-hermes/gpt-6.3-astra",
                        "reasoningEffort": "high",
                        "fastMode": True,
                        "ultrafast": True,
                        "cause": "provider-error",
                    },
                }
            )
            conn.execute(
                "UPDATE projection_agents SET model = ?, agent_json = ? WHERE agent_id = 'agent-a'",
                ("gemini-helium", json.dumps(agent_a)),
            )
            conn.commit()
            conn.close()

            cfg_dir = root / "repo-cfg"
            export_openbot(output_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password)
            binding_path(cfg_dir).unlink()

            dst_dir = root / "dst-data"
            dst_dir.mkdir()
            create_empty_v73_db(dst_dir / OPENBOT_DB_FILENAME)
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=dst_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "dst-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            assert_valid_openbot_db_records(self, dst_dir / OPENBOT_DB_FILENAME)
            conn = sqlite3.connect(dst_dir / OPENBOT_DB_FILENAME)
            row = conn.execute(
                "SELECT model, agent_json FROM projection_agents WHERE json_extract(agent_json, '$.name') = 'Agent A'"
            ).fetchone()
            conn.close()
            self.assertIsNotNone(row)
            assert row is not None
            stored_model_col, stored_json = row
            record = json.loads(stored_json)
            self.assertEqual(stored_model_col, "codex-pooler-hermes/gpt-6.3-astra")
            self.assertEqual(record["provider"], "pi")
            self.assertEqual(record["model"], "codex-pooler-hermes/gpt-6.3-astra")
            self.assertEqual(record["reasoningEffort"], "high")
            self.assertIs(record["fastMode"], True)
            self.assertIs(record["ultrafast"], True)
            self.assertNotIn("usageLimitReturn", record)
            self.assertNotIn("pendingRuntime", record)
            self.assertNotIn("providerAccountId", record)
            self.assertNotIn("pinnedAccountId", record)
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=dst_dir, vault_key=password).operations,
                (),
            )

    def test_apply_clears_transient_runtime_state_and_reconciles_accounts(self) -> None:
        password = "apply-failover-existing-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            db_path = data_dir / OPENBOT_DB_FILENAME

            cfg_dir = root / "repo-cfg"
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            base_meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))

            def write_db_agent(updates: dict[str, Any]) -> dict[str, Any]:
                conn = sqlite3.connect(db_path)
                row = conn.execute(
                    "SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'"
                ).fetchone()
                current = json.loads(row[0])
                for key in ("usageLimitReturn", "pendingRuntime", "providerAccountId", "pinnedAccountId", "fastMode", "ultrafast"):
                    current.pop(key, None)
                current.update(updates)
                conn.execute(
                    "UPDATE projection_agents SET model = ?, agent_json = ? WHERE agent_id = 'agent-a'",
                    (current["model"], json.dumps(current)),
                )
                conn.commit()
                conn.close()
                return current

            def read_db_agent() -> tuple[str, dict[str, Any]]:
                conn = sqlite3.connect(db_path)
                row = conn.execute(
                    "SELECT model, agent_json FROM projection_agents WHERE agent_id = 'agent-a'"
                ).fetchone()
                conn.close()
                return str(row[0]), json.loads(row[1])

            write_db_agent(
                {
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "fastMode": False,
                    "providerAccountId": "backup-acct",
                    "pinnedAccountId": "stale-pin",
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "local/gpt-test",
                        "reasoningEffort": "high",
                        "providerAccountId": "orig-acct",
                        "cause": "provider-error",
                    },
                }
            )
            edited = copy.deepcopy(base_meta_a)
            edited["title"] = "Title A Updated"
            meta_a_path.write_text(json.dumps(edited, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            assert_valid_openbot_db_records(self, db_path)
            col_model, rec = read_db_agent()
            self.assertEqual(col_model, "local/gpt-test")
            self.assertEqual(rec["provider"], "pi")
            self.assertEqual(rec["model"], "local/gpt-test")
            self.assertEqual(rec["providerAccountId"], "orig-acct")
            self.assertNotIn("pinnedAccountId", rec)
            self.assertNotIn("usageLimitReturn", rec)
            self.assertNotIn("pendingRuntime", rec)
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            write_db_agent(
                {
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "providerAccountId": "backup-acct",
                    "pinnedAccountId": "backup-acct",
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "local/gpt-test",
                        "reasoningEffort": "high",
                        "providerAccountId": "orig-acct",
                        "cause": "provider-error",
                    },
                }
            )
            promoted = copy.deepcopy(edited)
            promoted["provider"] = "antigravity"
            promoted["model"] = "gemini-helium"
            promoted["reasoningEffort"] = "xhigh"
            meta_a_path.write_text(json.dumps(promoted, indent=2) + "\n", encoding="utf-8")
            promote_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            agent_op = next(op for op in promote_plan.operations if op.resource_type == "agent" and op.key == "agent-a")
            provider_change = next(c for c in agent_op.changes if c.field == "provider")
            self.assertEqual((provider_change.before, provider_change.after), ("pi", "antigravity"))
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            assert_valid_openbot_db_records(self, db_path)
            col_model, rec = read_db_agent()
            self.assertEqual(col_model, "gemini-helium")
            self.assertEqual(rec["provider"], "antigravity")
            self.assertEqual(rec["providerAccountId"], "backup-acct")
            self.assertEqual(rec["pinnedAccountId"], "backup-acct")
            self.assertNotIn("usageLimitReturn", rec)
            self.assertNotIn("pendingRuntime", rec)
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            write_db_agent(
                {
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "providerAccountId": "backup-acct",
                    "pinnedAccountId": "backup-acct",
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "local/gpt-test",
                        "reasoningEffort": "high",
                    },
                    "pendingRuntime": {
                        "provider": "codex",
                        "model": "gpt-5",
                        "reasoningEffort": "medium",
                        "providerAccountId": "codex-acct",
                    },
                }
            )
            switched = copy.deepcopy(promoted)
            switched["provider"] = "claude"
            switched["model"] = "claude-sonnet-4-6"
            switched["reasoningEffort"] = "medium"
            meta_a_path.write_text(json.dumps(switched, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            assert_valid_openbot_db_records(self, db_path)
            col_model, rec = read_db_agent()
            self.assertEqual(col_model, "claude-sonnet-4-6")
            self.assertEqual(rec["provider"], "claude")
            self.assertNotIn("providerAccountId", rec)
            self.assertNotIn("pinnedAccountId", rec)
            self.assertNotIn("usageLimitReturn", rec)
            self.assertNotIn("pendingRuntime", rec)
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            write_db_agent(
                {
                    "provider": "pi",
                    "model": "local/gpt-test",
                    "reasoningEffort": "high",
                    "providerAccountId": "pi-acct",
                    "pinnedAccountId": "claude-acct",
                    "pendingRuntime": {
                        "provider": "claude",
                        "model": "claude-sonnet-4-6",
                        "reasoningEffort": "medium",
                        "providerAccountId": "claude-acct",
                    },
                }
            )
            keep_pending = copy.deepcopy(switched)
            keep_pending["title"] = "Title A Pending Kept"
            meta_a_path.write_text(json.dumps(keep_pending, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            _, rec = read_db_agent()
            self.assertEqual(rec["provider"], "claude")
            self.assertEqual(rec["providerAccountId"], "claude-acct")
            self.assertEqual(rec["pinnedAccountId"], "claude-acct")
            self.assertNotIn("pendingRuntime", rec)

            write_db_agent(
                {
                    "provider": "pi",
                    "model": "local/gpt-test",
                    "reasoningEffort": "high",
                    "providerAccountId": "pi-acct",
                    "pinnedAccountId": "claude-acct",
                    "pendingRuntime": {
                        "provider": "claude",
                        "model": "claude-sonnet-4-6",
                        "reasoningEffort": "medium",
                        "providerAccountId": "claude-acct",
                    },
                }
            )
            drop_pending = copy.deepcopy(keep_pending)
            drop_pending["provider"] = "codex"
            drop_pending["model"] = "gpt-5"
            drop_pending["reasoningEffort"] = "low"
            meta_a_path.write_text(json.dumps(drop_pending, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            _, rec = read_db_agent()
            self.assertEqual(rec["provider"], "codex")
            self.assertNotIn("providerAccountId", rec)
            self.assertNotIn("pinnedAccountId", rec)
            self.assertNotIn("pendingRuntime", rec)

            write_db_agent(
                {
                    "provider": "pi",
                    "model": "local/gpt-test",
                    "reasoningEffort": "high",
                    "providerAccountId": "pi-acct",
                    "pinnedAccountId": "claude-acct",
                    "pendingRuntime": {
                        "provider": "claude",
                        "model": "claude-sonnet-4-6",
                        "reasoningEffort": "medium",
                        "providerAccountId": "claude-acct",
                    },
                }
            )
            revert_to_current = copy.deepcopy(drop_pending)
            revert_to_current["provider"] = "pi"
            revert_to_current["model"] = "local/gpt-test"
            revert_to_current["reasoningEffort"] = "high"
            meta_a_path.write_text(json.dumps(revert_to_current, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            _, rec = read_db_agent()
            self.assertEqual(rec["provider"], "pi")
            self.assertEqual(rec["providerAccountId"], "pi-acct")
            self.assertNotIn("pinnedAccountId", rec)
            self.assertNotIn("pendingRuntime", rec)

    def test_randomized_runtime_override_export_plan_apply_property(self) -> None:
        rng = random.Random(20261220)
        password = "apply-runtime-prop-pw"
        providers = ["pi", "antigravity", "claude", "codex"]
        models = ["m-one", "m-two", "m-three"]
        efforts = ["low", "medium", "high", "xhigh"]
        modes = ["normal", "usageLimitReturn", "pendingRuntime", "both"]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "src-data"
            src_dir.mkdir()
            _seed_full_openbot_dir(src_dir, lambda s: _encrypt_host_secret(s, password))
            db_path = src_dir / OPENBOT_DB_FILENAME
            conn = sqlite3.connect(db_path)
            template_agent = json.loads(
                conn.execute("SELECT agent_json FROM projection_agents WHERE agent_id = 'agent-a'").fetchone()[0]
            )
            conn.close()

            for step in range(40):
                mode = rng.choice(modes)
                cur_provider = rng.choice(providers)
                cur_model = rng.choice(models)
                cur_effort = rng.choice(efforts)
                cur_fast = rng.choice([None, False, True])
                cur_ultra = rng.choice([False, True]) if cur_fast is True else False
                cur_acct = rng.choice([None, f"{cur_provider}-acct"])

                record = copy.deepcopy(template_agent)
                for key in (
                    "usageLimitReturn",
                    "pendingRuntime",
                    "providerAccountId",
                    "pinnedAccountId",
                    "fastMode",
                    "ultrafast",
                ):
                    record.pop(key, None)
                record.update(
                    {
                        "provider": cur_provider,
                        "model": cur_model,
                        "reasoningEffort": cur_effort,
                    }
                )
                if cur_fast is not None:
                    record["fastMode"] = cur_fast
                if cur_ultra:
                    record["ultrafast"] = True
                if cur_acct is not None:
                    record["providerAccountId"] = cur_acct

                intended_provider = cur_provider
                intended_model = cur_model
                intended_effort = cur_effort
                intended_acct = cur_acct

                if mode in {"usageLimitReturn", "both"}:
                    ret_provider = rng.choice(providers)
                    ret_model = rng.choice(models)
                    ret_effort = rng.choice(efforts)
                    ret_fast = rng.choice([None, False, True])
                    ret_ultra = rng.choice([False, True]) if ret_fast is True else False
                    ret_acct = rng.choice([None, f"{ret_provider}-acct"])
                    ulr: dict[str, Any] = {
                        "provider": ret_provider,
                        "model": ret_model,
                        "reasoningEffort": ret_effort,
                        "cause": rng.choice(["provider-error", "usage-limit"]),
                    }
                    if ret_fast is not None:
                        ulr["fastMode"] = ret_fast
                    if ret_ultra:
                        ulr["ultrafast"] = True
                    if ret_acct is not None:
                        ulr["providerAccountId"] = ret_acct
                    record["usageLimitReturn"] = ulr
                    intended_provider = ret_provider
                    intended_model = ret_model
                    intended_effort = ret_effort
                    intended_acct = ret_acct

                if mode in {"pendingRuntime", "both"}:
                    pend_provider = rng.choice(providers)
                    pend_model = rng.choice(models)
                    pend_effort = rng.choice(efforts)
                    pend_acct = rng.choice([None, f"{pend_provider}-acct"])
                    pr: dict[str, Any] = {
                        "provider": pend_provider,
                        "model": pend_model,
                        "reasoningEffort": pend_effort,
                    }
                    if pend_acct is not None:
                        pr["providerAccountId"] = pend_acct
                    record["pendingRuntime"] = pr
                    intended_provider = pend_provider
                    intended_model = pend_model
                    intended_effort = pend_effort
                    intended_acct = pend_acct

                pin_candidates = [None]
                if cur_acct is not None:
                    pin_candidates.append(cur_acct)
                if intended_acct is not None:
                    pin_candidates.append(intended_acct)
                pin_val = rng.choice(pin_candidates)
                if pin_val is not None:
                    record["pinnedAccountId"] = pin_val

                conn = sqlite3.connect(db_path)
                conn.execute(
                    "UPDATE projection_agents SET model = ?, agent_json = ? WHERE agent_id = 'agent-a'",
                    (cur_model, json.dumps(record)),
                )
                conn.commit()
                conn.close()

                cfg_dir = root / f"cfg-{step}"
                export_openbot(output_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password)
                meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
                meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
                self.assertEqual(meta_a["provider"], intended_provider)
                self.assertEqual(meta_a["model"], intended_model)
                self.assertEqual(meta_a["reasoningEffort"], intended_effort)

                initial_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password)
                self.assertEqual(initial_plan.operations, ())
                self.assertEqual(initial_plan.local_fingerprint, initial_plan.remote_fingerprint)

                fresh_cfg_dir = root / f"fresh-cfg-{step}"
                shutil.copytree(cfg_dir, fresh_cfg_dir)
                binding_path(fresh_cfg_dir).unlink()
                fresh_dir = root / f"fresh-{step}"
                fresh_dir.mkdir()
                create_empty_v73_db(fresh_dir / OPENBOT_DB_FILENAME)
                apply_openbot(
                    config_dir=fresh_cfg_dir,
                    openbot_data_dir=fresh_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / f"fresh-ws-{step}",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                conn = sqlite3.connect(fresh_dir / OPENBOT_DB_FILENAME)
                fresh_col, fresh_json = conn.execute(
                    "SELECT model, agent_json FROM projection_agents WHERE json_extract(agent_json, '$.name') = 'Agent A'"
                ).fetchone()
                conn.close()
                fresh_rec = json.loads(fresh_json)
                self.assertEqual(fresh_col, intended_model)
                self.assertEqual(fresh_rec["provider"], intended_provider)
                self.assertEqual(fresh_rec["model"], intended_model)
                self.assertEqual(fresh_rec["reasoningEffort"], intended_effort)
                self.assertNotIn("usageLimitReturn", fresh_rec)
                self.assertNotIn("pendingRuntime", fresh_rec)
                self.assertNotIn("providerAccountId", fresh_rec)
                self.assertNotIn("pinnedAccountId", fresh_rec)
                self.assertEqual(
                    plan_openbot(config_dir=fresh_cfg_dir, openbot_data_dir=fresh_dir, vault_key=password).operations,
                    (),
                )

                meta_a["title"] = f"Title Updated {step}"
                meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=src_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=src_dir / "workspaces",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                conn = sqlite3.connect(db_path)
                after_col, after_json = conn.execute(
                    "SELECT model, agent_json FROM projection_agents WHERE agent_id = 'agent-a'"
                ).fetchone()
                conn.close()
                after_rec = json.loads(after_json)
                self.assertEqual(after_col, intended_model)
                self.assertEqual(after_rec["provider"], intended_provider)
                self.assertEqual(after_rec["model"], intended_model)
                self.assertEqual(after_rec["reasoningEffort"], intended_effort)
                self.assertNotIn("usageLimitReturn", after_rec)
                self.assertNotIn("pendingRuntime", after_rec)
                if intended_acct is not None:
                    self.assertEqual(after_rec.get("providerAccountId"), intended_acct)
                else:
                    self.assertNotIn("providerAccountId", after_rec)
                if "pinnedAccountId" in after_rec:
                    self.assertEqual(
                        after_rec["pinnedAccountId"],
                        after_rec.get("providerAccountId") or "default",
                    )
                self.assertEqual(
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password).operations,
                    (),
                )

    def test_property_allow_new_chat_defaults_overrides_and_effective_permission_roundtrip(self) -> None:
        rng = random.Random(20261222)
        password = "apply-prop-allow-new-chat-pw"
        server_modes = ("missing", "partial", "true", "false", "bad_value", "bad_version")
        agent_modes: tuple[Any, ...] = (None, True, False, "invalid", 1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for step in range(20):
                src_dir = root / f"src-{step}"
                src_dir.mkdir()
                _seed_full_openbot_dir(src_dir, lambda s: _encrypt_host_secret(s, password))

                server_mode = (
                    server_modes[step] if step < len(server_modes) else rng.choice(server_modes)
                )
                defaults_path = src_dir / SERVER_PREFERENCE_FILES["agentDefaults"]
                if server_mode == "missing":
                    defaults_path.unlink(missing_ok=True)
                elif server_mode == "partial":
                    defaults_path.write_text(json.dumps({"version": 1}), encoding="utf-8")
                elif server_mode == "true":
                    defaults_path.write_text(
                        json.dumps({"version": 1, "allowNewChat": True}),
                        encoding="utf-8",
                    )
                elif server_mode == "false":
                    defaults_path.write_text(
                        json.dumps({"version": 1, "allowNewChat": False}),
                        encoding="utf-8",
                    )
                elif server_mode == "bad_value":
                    defaults_path.write_text(
                        json.dumps({"version": 1, "allowNewChat": "false"}),
                        encoding="utf-8",
                    )
                elif server_mode == "bad_version":
                    defaults_path.write_text(
                        json.dumps({"version": True, "allowNewChat": False}),
                        encoding="utf-8",
                    )

                expected_server_default = server_mode != "false"
                raw_overrides = {
                    "agent-a": rng.choice(agent_modes),
                    "agent-b": rng.choice(agent_modes),
                }
                expected_overrides = {
                    aid: (val if isinstance(val, bool) else None)
                    for aid, val in raw_overrides.items()
                }

                db_path = src_dir / OPENBOT_DB_FILENAME
                conn = sqlite3.connect(db_path)
                for aid, raw_val in raw_overrides.items():
                    rec = json.loads(
                        conn.execute(
                            "SELECT agent_json FROM projection_agents WHERE agent_id = ?",
                            (aid,),
                        ).fetchone()[0]
                    )
                    if raw_val is None:
                        rec.pop("allowNewChat", None)
                    else:
                        rec["allowNewChat"] = raw_val
                    conn.execute(
                        "UPDATE projection_agents SET agent_json = ? WHERE agent_id = ?",
                        (json.dumps(rec), aid),
                    )
                conn.commit()
                conn.close()

                cfg_dir = root / f"cfg-{step}"
                export_openbot(output_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password)

                exported_server = json.loads((cfg_dir / "server.json").read_text(encoding="utf-8"))
                self.assertIs(
                    exported_server["agentDefaults"]["allowNewChat"],
                    expected_server_default,
                )
                for aid, exp_override in expected_overrides.items():
                    meta = json.loads(
                        (cfg_dir / "agents" / aid / "metadata.json").read_text(encoding="utf-8")
                    )
                    prefs = meta["preferences"]
                    if exp_override is None:
                        self.assertNotIn("allowNewChat", prefs)
                    else:
                        self.assertIs(prefs.get("allowNewChat"), exp_override)

                fmt_res = format_openbot(config_dir=cfg_dir, check=True)
                self.assertFalse(fmt_res.changed)

                src_plan = plan_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=src_dir,
                    vault_key=password,
                )
                self.assertEqual(src_plan.operations, ())

                fresh_cfg = root / f"fresh-cfg-{step}"
                shutil.copytree(cfg_dir, fresh_cfg)
                binding_path(fresh_cfg).unlink()
                shutil.rmtree(fresh_cfg / "skills" / ".cache", ignore_errors=True)
                fresh_dir = root / f"fresh-{step}"
                fresh_dir.mkdir()
                create_empty_v73_db(fresh_dir / OPENBOT_DB_FILENAME)

                apply_openbot(
                    config_dir=fresh_cfg,
                    openbot_data_dir=fresh_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / f"fresh-ws-{step}",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                fresh_defaults = json.loads(
                    (fresh_dir / SERVER_PREFERENCE_FILES["agentDefaults"]).read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(fresh_defaults["version"], 1)
                self.assertIs(fresh_defaults["allowNewChat"], expected_server_default)

                conn = sqlite3.connect(fresh_dir / OPENBOT_DB_FILENAME)
                fresh_agents = {
                    rec["name"]: rec
                    for (raw,) in conn.execute("SELECT agent_json FROM projection_agents").fetchall()
                    for rec in (json.loads(raw),)
                }
                conn.close()
                for name, aid in (("Agent A", "agent-a"), ("Agent B", "agent-b")):
                    rec = fresh_agents[name]
                    exp_override = expected_overrides[aid]
                    if exp_override is None:
                        self.assertNotIn("allowNewChat", rec)
                    else:
                        self.assertIs(rec.get("allowNewChat"), exp_override)
                    effective_before = (
                        exp_override if exp_override is not None else expected_server_default
                    )
                    effective_after = (
                        rec["allowNewChat"]
                        if isinstance(rec.get("allowNewChat"), bool)
                        else fresh_defaults["allowNewChat"]
                    )
                    self.assertIs(effective_after, effective_before)

                self.assertEqual(
                    plan_openbot(
                        config_dir=fresh_cfg,
                        openbot_data_dir=fresh_dir,
                        vault_key=password,
                    ).operations,
                    (),
                )
                re_export = export_openbot(
                    output_dir=fresh_cfg,
                    openbot_data_dir=fresh_dir,
                    vault_key=password,
                )
                self.assertFalse(re_export.changed)

                next_server_default = not expected_server_default
                next_a_override = rng.choice((None, True, False))
                server_path = fresh_cfg / "server.json"
                server_data = json.loads(server_path.read_text(encoding="utf-8"))
                server_data["agentDefaults"]["allowNewChat"] = next_server_default
                server_path.write_text(json.dumps(server_data, indent=2) + "\n", encoding="utf-8")

                meta_a_path = fresh_cfg / "agents" / "agent-a" / "metadata.json"
                meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
                if next_a_override is None:
                    meta_a["preferences"].pop("allowNewChat", None)
                else:
                    meta_a["preferences"]["allowNewChat"] = next_a_override
                meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

                apply_openbot(
                    config_dir=fresh_cfg,
                    openbot_data_dir=fresh_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / f"fresh-ws-{step}",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                updated_defaults = json.loads(
                    (fresh_dir / SERVER_PREFERENCE_FILES["agentDefaults"]).read_text(
                        encoding="utf-8"
                    )
                )
                self.assertIs(updated_defaults["allowNewChat"], next_server_default)
                conn = sqlite3.connect(fresh_dir / OPENBOT_DB_FILENAME)
                updated_a = json.loads(
                    conn.execute(
                        "SELECT agent_json FROM projection_agents WHERE json_extract(agent_json, '$.name') = 'Agent A'"
                    ).fetchone()[0]
                )
                conn.close()
                if next_a_override is None:
                    self.assertNotIn("allowNewChat", updated_a)
                else:
                    self.assertIs(updated_a.get("allowNewChat"), next_a_override)
                self.assertEqual(
                    plan_openbot(
                        config_dir=fresh_cfg,
                        openbot_data_dir=fresh_dir,
                        vault_key=password,
                    ).operations,
                    (),
                )

    def test_apply_rejects_non_boolean_allow_new_chat_before_mutation(self) -> None:
        password = "apply-invalid-allow-new-chat-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            db_before = (data_dir / OPENBOT_DB_FILENAME).read_bytes()
            defaults_path = data_dir / SERVER_PREFERENCE_FILES["agentDefaults"]
            defaults_existed = defaults_path.exists()

            server_path = cfg_dir / "server.json"
            server_data = json.loads(server_path.read_text(encoding="utf-8"))
            server_data["agentDefaults"]["allowNewChat"] = "yes"
            server_path.write_text(json.dumps(server_data, indent=2) + "\n", encoding="utf-8")

            meta_a_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["preferences"]["allowNewChat"] = 1
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            with self.assertRaises(PlanError) as ctx:
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertIn("server.json.agentDefaults.allowNewChat: expected boolean", ctx.exception.errors)
            self.assertIn(
                "agents/agent-a/metadata.json.preferences.allowNewChat: expected boolean",
                ctx.exception.errors,
            )
            self.assertEqual((data_dir / OPENBOT_DB_FILENAME).read_bytes(), db_before)
            self.assertEqual(defaults_path.exists(), defaults_existed)

    def test_property_channel_retry_rule_and_parallel_limit_roundtrip_and_default_preservation(self) -> None:
        rng = random.Random(2026122201)
        password = "apply-prop-ch-retry-parallel-pw"
        raw_retry_choices: tuple[Any, ...] = (None, "wait", "backup", "lead", "invalid", 1)
        raw_parallel_choices: tuple[Any, ...] = (None, 1, 2, 3, 4, 8, 0, 9, True, "4")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for step in range(20):
                src_dir = root / f"src-{step}"
                src_dir.mkdir()
                _seed_full_openbot_dir(src_dir, lambda s: _encrypt_host_secret(s, password))

                raw_retry = (
                    raw_retry_choices[step] if step < len(raw_retry_choices) else rng.choice(raw_retry_choices)
                )
                raw_parallel = (
                    raw_parallel_choices[step] if step < len(raw_parallel_choices) else rng.choice(raw_parallel_choices)
                )
                expected_retry = raw_retry if raw_retry in ("backup", "lead") else None
                expected_parallel = (
                    raw_parallel
                    if isinstance(raw_parallel, int)
                    and not isinstance(raw_parallel, bool)
                    and 1 <= raw_parallel <= 8
                    and raw_parallel != 2
                    else None
                )

                src_db = src_dir / OPENBOT_DB_FILENAME
                conn = sqlite3.connect(src_db)
                ch_rec = json.loads(
                    conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
                )
                if raw_retry is None:
                    ch_rec.pop("retryRule", None)
                else:
                    ch_rec["retryRule"] = raw_retry
                if raw_parallel is None:
                    ch_rec.pop("parallelLimit", None)
                else:
                    ch_rec["parallelLimit"] = raw_parallel
                conn.execute(
                    "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                    (json.dumps(ch_rec),),
                )
                conn.commit()
                conn.close()

                cfg_dir = root / f"cfg-{step}"
                export_openbot(output_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password)
                exported_channels = json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))
                self.assertEqual(len(exported_channels), 1)
                if expected_retry is None:
                    self.assertNotIn("retryRule", exported_channels[0])
                else:
                    self.assertEqual(exported_channels[0]["retryRule"], expected_retry)
                if expected_parallel is None:
                    self.assertNotIn("parallelLimit", exported_channels[0])
                else:
                    self.assertEqual(exported_channels[0]["parallelLimit"], expected_parallel)

                self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)
                src_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password)
                self.assertEqual(src_plan.operations, ())

                fresh_dir = root / f"fresh-{step}"
                fresh_dir.mkdir()
                create_empty_v73_db(fresh_dir / OPENBOT_DB_FILENAME)
                fresh_cfg = root / f"fresh-cfg-{step}"
                shutil.copytree(cfg_dir, fresh_cfg, ignore=shutil.ignore_patterns(".cache"))

                apply_openbot(
                    config_dir=fresh_cfg,
                    openbot_data_dir=fresh_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / f"agents-{step}",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                assert_valid_openbot_db_records(self, fresh_dir / OPENBOT_DB_FILENAME)

                conn = sqlite3.connect(fresh_dir / OPENBOT_DB_FILENAME)
                applied_rec = json.loads(
                    conn.execute("SELECT channel_json FROM projection_channels").fetchone()[0]
                )
                conn.close()
                if expected_retry is None:
                    self.assertNotIn("retryRule", applied_rec)
                else:
                    self.assertEqual(applied_rec.get("retryRule"), expected_retry)
                if expected_parallel is None:
                    self.assertNotIn("parallelLimit", applied_rec)
                else:
                    self.assertEqual(applied_rec.get("parallelLimit"), expected_parallel)

                self.assertEqual(
                    plan_openbot(config_dir=fresh_cfg, openbot_data_dir=fresh_dir, vault_key=password).operations,
                    (),
                )
                reexport = export_openbot(output_dir=fresh_cfg, openbot_data_dir=fresh_dir, vault_key=password)
                self.assertFalse(reexport.changed)

                next_retry = rng.choice((None, "wait", "backup", "lead"))
                next_parallel = rng.choice((None, 1, 2, 3, 5, 8))
                desired_channels = json.loads((fresh_cfg / "channels.json").read_text(encoding="utf-8"))
                if next_retry is None:
                    desired_channels[0].pop("retryRule", None)
                else:
                    desired_channels[0]["retryRule"] = next_retry
                if next_parallel is None:
                    desired_channels[0].pop("parallelLimit", None)
                else:
                    desired_channels[0]["parallelLimit"] = next_parallel
                (fresh_cfg / "channels.json").write_text(
                    json.dumps(desired_channels, indent=2) + "\n",
                    encoding="utf-8",
                )

                apply_openbot(
                    config_dir=fresh_cfg,
                    openbot_data_dir=fresh_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / f"agents-{step}",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                assert_valid_openbot_db_records(self, fresh_dir / OPENBOT_DB_FILENAME)

                conn = sqlite3.connect(fresh_dir / OPENBOT_DB_FILENAME)
                updated_rec = json.loads(
                    conn.execute("SELECT channel_json FROM projection_channels").fetchone()[0]
                )
                conn.close()
                expected_next_retry = next_retry if next_retry in ("backup", "lead") else None
                expected_next_parallel = next_parallel if next_parallel not in (None, 2) else None
                if expected_next_retry is None:
                    self.assertNotIn("retryRule", updated_rec)
                else:
                    self.assertEqual(updated_rec.get("retryRule"), expected_next_retry)
                if expected_next_parallel is None:
                    self.assertNotIn("parallelLimit", updated_rec)
                else:
                    self.assertEqual(updated_rec.get("parallelLimit"), expected_next_parallel)

                self.assertEqual(
                    plan_openbot(config_dir=fresh_cfg, openbot_data_dir=fresh_dir, vault_key=password).operations,
                    (),
                )

            untouched_dir = root / "untouched-openbot"
            untouched_dir.mkdir()
            _seed_full_openbot_dir(untouched_dir, lambda s: _encrypt_host_secret(s, password))
            untouched_cfg = root / "untouched-cfg"
            export_openbot(output_dir=untouched_cfg, openbot_data_dir=untouched_dir, vault_key=password)

            conn = sqlite3.connect(untouched_dir / OPENBOT_DB_FILENAME)
            ch_row = json.loads(
                conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
            )
            ch_row["retryRule"] = "wait"
            ch_row["parallelLimit"] = 2
            rev_before = ch_row["revision"]
            conn.execute(
                "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                (json.dumps(ch_row),),
            )
            events_before = conn.execute(
                "SELECT COUNT(*) FROM orchestration_events WHERE aggregate_type = 'channel' AND aggregate_id = 'ch-1'"
            ).fetchone()[0]
            conn.commit()
            conn.close()

            meta_a_path = untouched_cfg / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["title"] = "Updated Title Only"
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            untouched_plan = plan_openbot(
                config_dir=untouched_cfg,
                openbot_data_dir=untouched_dir,
                vault_key=password,
            )
            self.assertEqual([(op.resource_type, op.key) for op in untouched_plan.operations], [("agent", "agent-a")])

            apply_openbot(
                config_dir=untouched_cfg,
                openbot_data_dir=untouched_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "untouched-agents",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            conn = sqlite3.connect(untouched_dir / OPENBOT_DB_FILENAME)
            ch_after = json.loads(
                conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
            )
            events_after = conn.execute(
                "SELECT COUNT(*) FROM orchestration_events WHERE aggregate_type = 'channel' AND aggregate_id = 'ch-1'"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(ch_after["revision"], rev_before)
            self.assertEqual(ch_after["retryRule"], "wait")
            self.assertEqual(ch_after["parallelLimit"], 2)
            self.assertEqual(events_after, events_before)

    def test_apply_rejects_invalid_channel_retry_rule_and_parallel_limit_before_mutation(self) -> None:
        password = "apply-invalid-ch-retry-parallel-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            db_before = (data_dir / OPENBOT_DB_FILENAME).read_bytes()
            channels_path = cfg_dir / "channels.json"
            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            channels[0]["retryRule"] = "auto"
            channels[0]["parallelLimit"] = 9
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

            with self.assertRaises(PlanError) as ctx:
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertIn("channels.json[0].retryRule: expected one of 'wait', 'backup', 'lead'", ctx.exception.errors)
            self.assertIn("channels.json[0].parallelLimit: expected integer between 1 and 8", ctx.exception.errors)
            self.assertEqual((data_dir / OPENBOT_DB_FILENAME).read_bytes(), db_before)

    def test_agent_memory_source_lifecycle_fresh_db_transitions_repairs_and_reserved_preservation(self) -> None:
        password = "apply-memory-source-lifecycle-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "fresh-openbot"
            data_dir.mkdir()
            db_path = data_dir / OPENBOT_DB_FILENAME
            create_empty_v73_db(db_path)

            reserved_server_id = f"memory-hindsight-{WORKFLOW_BUILDER_AGENT_ID}"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                INSERT INTO projection_agents (
                    agent_id, thread_id, model, updated_at, sort_order, agent_json, last_event_sequence
                ) VALUES (?, NULL, 'local/m', '2026-12-05T00:00:00Z', 0, ?, 0)
                """,
                (
                    WORKFLOW_BUILDER_AGENT_ID,
                    json.dumps(
                        {
                            "id": WORKFLOW_BUILDER_AGENT_ID,
                            "name": "Workflow Builder",
                            "title": "Built-in",
                            "description": "Built-in",
                            "avatarSeed": "wf",
                            "avatarHue": None,
                            "avatarUrl": None,
                            "provider": "pi",
                            "model": "local/m",
                            "reasoningEffort": "high",
                            "notifications": True,
                            "threadId": None,
                            "workspacePath": str(root / "reserved-ws"),
                            "preview": "No messages yet",
                            "updatedAt": "2026-12-05T00:00:00Z",
                            "memory": True,
                            "memorySource": {
                                "app": "hindsight",
                                "mcpServerId": reserved_server_id,
                            },
                        }
                    ),
                ),
            )
            conn.execute(
                """
                INSERT INTO projection_mcp_servers (
                    mcp_server_id, name, transport, enabled, command, args_json,
                    env_json, env_passthrough_json, working_directory, url, headers_json,
                    position, created_at, updated_at
                ) VALUES (
                    ?, ?, 'http', 1, '', '[]', '[]', '[]', '', ?, '[]',
                    0, '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z'
                )
                """,
                (
                    reserved_server_id,
                    f"Hindsight memory-{WORKFLOW_BUILDER_AGENT_ID}",
                    f"http://localhost:8888/mcp#account-memory-{WORKFLOW_BUILDER_AGENT_ID}",
                ),
            )
            conn.commit()
            conn.close()
            (data_dir / MCP_ACCESS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "revision": 1,
                        "servers": {
                            reserved_server_id: {"agents": [], "everyone": "use", "roles": {}},
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "channels.json").write_text("[]\n", encoding="utf-8")
            (cfg_dir / "mcp.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "",
                            "name": "codebase-memory-mcp",
                            "transport": "stdio",
                            "enabled": True,
                            "command": "codebase-memory-mcp",
                            "args": [],
                            "env": [],
                            "envPassthrough": [],
                            "workingDirectory": "",
                            "url": "",
                            "headers": [],
                            "allowAllAgents": True,
                        }
                    ],
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "server.json").write_text(
                json.dumps(DEFAULT_SERVER_PREFERENCES, indent=2) + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "customProviders": [],
                        "customAgents": [],
                        "sidebarSections": [],
                        "routineFlows": [],
                        "cleared": [],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "vault.json").write_text(
                json.dumps({"logins": [], "cards": [], "contact_info": [], "api_keys": {}}, indent=2) + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "workflows.json").write_text("[]\n", encoding="utf-8")

            def _write_agent(key: str, name: str, prefs: dict[str, Any]) -> None:
                agent_dir = cfg_dir / "agents" / key
                agent_dir.mkdir(parents=True, exist_ok=True)
                (agent_dir / "metadata.json").write_text(
                    json.dumps(
                        {
                            "name": name,
                            "title": "",
                            "description": "",
                            "avatarSeed": key,
                            "avatarHue": None,
                            "avatar": None,
                            "provider": "pi",
                            "model": "local/m",
                            "reasoningEffort": "high",
                            "notifications": True,
                            "skills": [],
                            "mcpServers": [],
                            "files": None,
                            "routines": [],
                            "preferences": prefs,
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )

            _write_agent(
                "hs-local",
                "HS Local",
                {
                    "autoApprove": True,
                    "memorySource": {
                        "app": "hindsight",
                        "url": "http://localhost:8888/mcp",
                        "apiKey": "hs-live-secret",
                        "bankId": "shared-bank",
                    },
                },
            )
            _write_agent(
                "hs-single",
                "HS Single",
                {
                    "autoApprove": True,
                    "memorySource": {
                        "app": "hindsight",
                        "url": "http://localhost:8888/mcp/solo-bank/",
                    },
                },
            )
            _write_agent(
                "mem0-agent",
                "Mem0 Agent",
                {
                    "autoApprove": True,
                    "memorySource": {"app": "mem0"},
                },
            )
            _write_agent("off-agent", "Off Agent", {"memory": False, "autoApprove": True})
            _write_agent("builtin-agent", "Builtin Agent", {"autoApprove": True})

            format_openbot(config_dir=cfg_dir)
            pre_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertNotIn("hs-live-secret", render_plan(pre_plan))

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            assert_valid_openbot_db_records(self, db_path)

            bindings = load_bindings(cfg_dir, data_dir)
            agent_ids = {b.key: b.remote_id for b in bindings if b.resource_type == "agent"}
            conn = sqlite3.connect(db_path)
            agents_db = {
                str(row[0]): json.loads(str(row[1]))
                for row in conn.execute("SELECT agent_id, agent_json FROM projection_agents").fetchall()
            }
            mcps_db = {
                str(row[0]): {
                    "name": str(row[1]),
                    "transport": str(row[2]),
                    "enabled": bool(row[3]),
                    "url": str(row[4]),
                    "headers": json.loads(str(row[5])),
                    "position": int(row[6]),
                }
                for row in conn.execute(
                    "SELECT mcp_server_id, name, transport, enabled, url, headers_json, position FROM projection_mcp_servers"
                ).fetchall()
            }
            conn.close()

            hs_local_id = agent_ids["hs-local"]
            hs_local_sid = agent_memory_app_server_id("hindsight", hs_local_id)
            hs_local_acct = agent_memory_app_account_id(hs_local_id)
            self.assertIs(agents_db[hs_local_id]["memory"], True)
            self.assertEqual(
                agents_db[hs_local_id]["memorySource"],
                {"app": "hindsight", "mcpServerId": hs_local_sid, "bankId": "shared-bank"},
            )
            self.assertEqual(
                mcps_db[hs_local_sid],
                {
                    "name": f"Hindsight {hs_local_acct}",
                    "transport": "http",
                    "enabled": True,
                    "url": mcp_account_url("http://localhost:8888/mcp", hs_local_acct),
                    "headers": [{"key": "Authorization", "value": "Bearer hs-live-secret"}],
                    "position": 1,
                },
            )

            hs_single_id = agent_ids["hs-single"]
            hs_single_sid = agent_memory_app_server_id("hindsight", hs_single_id)
            hs_single_acct = agent_memory_app_account_id(hs_single_id)
            self.assertEqual(
                agents_db[hs_single_id]["memorySource"],
                {"app": "hindsight", "mcpServerId": hs_single_sid},
            )
            self.assertEqual(
                mcps_db[hs_single_sid]["url"],
                mcp_account_url("http://localhost:8888/mcp/solo-bank/", hs_single_acct),
            )
            self.assertEqual(mcps_db[hs_single_sid]["headers"], [])

            mem0_id = agent_ids["mem0-agent"]
            mem0_sid = agent_memory_app_server_id("mem0", mem0_id)
            mem0_acct = agent_memory_app_account_id(mem0_id)
            self.assertEqual(
                agents_db[mem0_id]["memorySource"],
                {"app": "mem0", "mcpServerId": mem0_sid},
            )
            self.assertEqual(
                mcps_db[mem0_sid]["url"],
                mcp_account_url("https://mcp.mem0.ai/mcp/", mem0_acct),
            )

            self.assertIs(agents_db[agent_ids["off-agent"]]["memory"], False)
            self.assertNotIn("memorySource", agents_db[agent_ids["off-agent"]])
            self.assertNotIn("memory", agents_db[agent_ids["builtin-agent"]])
            self.assertNotIn("memorySource", agents_db[agent_ids["builtin-agent"]])
            self.assertIn(reserved_server_id, mcps_db)

            access_raw = json.loads((data_dir / MCP_ACCESS_FILENAME).read_text(encoding="utf-8"))
            for sid in (hs_local_sid, hs_single_sid, mem0_sid, reserved_server_id):
                self.assertEqual(access_raw["servers"][sid]["agents"], [])

            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            self.assertFalse(
                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).changed
            )
            self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)

            conn = sqlite3.connect(db_path)
            conn.execute(
                "UPDATE projection_mcp_servers SET enabled = 0, url = 'http://localhost:8888/mcp' WHERE mcp_server_id = ?",
                (hs_local_sid,),
            )
            stale_mem0_sid = agent_memory_app_server_id("mem0", hs_local_id)
            conn.execute(
                """
                INSERT INTO projection_mcp_servers (
                    mcp_server_id, name, transport, enabled, command, args_json,
                    env_json, env_passthrough_json, working_directory, url, headers_json,
                    position, created_at, updated_at
                ) VALUES (?, ?, 'http', 1, '', '[]', '[]', '[]', '', ?, '[]', 99, '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')
                """,
                (
                    stale_mem0_sid,
                    f"Mem0 {hs_local_acct}",
                    mcp_account_url("https://mcp.mem0.ai/mcp/", hs_local_acct),
                ),
            )
            builtin_id = agent_ids["builtin-agent"]
            stale_builtin_sid = agent_memory_app_server_id("hindsight", builtin_id)
            builtin_acct = agent_memory_app_account_id(builtin_id)
            conn.execute(
                """
                INSERT INTO projection_mcp_servers (
                    mcp_server_id, name, transport, enabled, command, args_json,
                    env_json, env_passthrough_json, working_directory, url, headers_json,
                    position, created_at, updated_at
                ) VALUES (?, ?, 'http', 1, '', '[]', '[]', '[]', '', ?, '[]', 100, '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')
                """,
                (
                    stale_builtin_sid,
                    f"Hindsight {builtin_acct}",
                    mcp_account_url("http://localhost:8888/mcp", builtin_acct),
                ),
            )
            conn.commit()
            conn.close()
            del access_raw["servers"][hs_local_sid]
            access_raw["servers"][stale_builtin_sid] = {"agents": [], "everyone": "use", "roles": {}}
            (data_dir / MCP_ACCESS_FILENAME).write_text(json.dumps(access_raw, indent=2) + "\n", encoding="utf-8")

            repair_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(
                [(op.resource_type, op.key) for op in repair_plan.operations],
                [("agent", "builtin-agent"), ("agent", "hs-local")],
            )
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            conn = sqlite3.connect(db_path)
            repaired_mcp_ids = {
                str(row[0])
                for row in conn.execute("SELECT mcp_server_id FROM projection_mcp_servers").fetchall()
            }
            conn.close()
            self.assertNotIn(stale_mem0_sid, repaired_mcp_ids)
            self.assertNotIn(stale_builtin_sid, repaired_mcp_ids)
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            _write_agent("hs-local", "HS Local", {"autoApprove": True, "memorySource": {"app": "mem0"}})
            _write_agent("mem0-agent", "Mem0 Agent", {"memory": False, "autoApprove": True})
            shutil.rmtree(cfg_dir / "agents" / "hs-single")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            conn = sqlite3.connect(db_path)
            after_mcp_ids = {
                str(row[0])
                for row in conn.execute("SELECT mcp_server_id FROM projection_mcp_servers").fetchall()
            }
            conn.close()
            self.assertNotIn(hs_local_sid, after_mcp_ids)
            self.assertNotIn(hs_single_sid, after_mcp_ids)
            self.assertNotIn(mem0_sid, after_mcp_ids)
            self.assertIn(agent_memory_app_server_id("mem0", hs_local_id), after_mcp_ids)
            self.assertIn(reserved_server_id, after_mcp_ids)
            access_after = json.loads((data_dir / MCP_ACCESS_FILENAME).read_text(encoding="utf-8"))
            self.assertNotIn(hs_local_sid, access_after["servers"])
            self.assertNotIn(hs_single_sid, access_after["servers"])
            self.assertNotIn(mem0_sid, access_after["servers"])
            self.assertEqual(
                access_after["servers"][agent_memory_app_server_id("mem0", hs_local_id)]["agents"],
                [],
            )
            self.assertIn(reserved_server_id, access_after["servers"])

            db_before_invalid = db_path.read_bytes()
            _write_agent(
                "hs-local",
                "HS Local",
                {
                    "memory": False,
                    "memorySource": {"app": "hindsight", "url": "ftp://bad"},
                    "autoApprove": True,
                },
            )
            with self.assertRaises(PlanError):
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents-ws",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertEqual(db_path.read_bytes(), db_before_invalid)

    def test_property_agent_memory_source_roundtrip_and_openbot_contract(self) -> None:
        password = "prop-memory-source-pw"
        rng = random.Random(20261225)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            db_path = data_dir / OPENBOT_DB_FILENAME
            create_empty_v73_db(db_path)

            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "channels.json").write_text("[]\n", encoding="utf-8")
            (cfg_dir / "mcp.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "",
                            "name": "shared-mcp",
                            "transport": "stdio",
                            "enabled": True,
                            "command": "echo",
                            "args": ["ok"],
                            "env": [],
                            "envPassthrough": [],
                            "workingDirectory": "",
                            "url": "",
                            "headers": [],
                            "allowAllAgents": True,
                        }
                    ],
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "server.json").write_text(
                json.dumps(DEFAULT_SERVER_PREFERENCES, indent=2) + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "customProviders": [],
                        "customAgents": [],
                        "sidebarSections": [],
                        "routineFlows": [],
                        "cleared": [],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "vault.json").write_text(
                json.dumps({"logins": [], "cards": [], "contact_info": [], "api_keys": {}}, indent=2) + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "workflows.json").write_text("[]\n", encoding="utf-8")

            agent_keys = ("alpha", "beta", "gamma")
            for step in range(25):
                secrets_this_step: list[str] = []
                for key in agent_keys:
                    mode = rng.choice(
                        ("openbot", "off", "mem0", "hs-cloud", "hs-cloud-key", "hs-local", "hs-single")
                    )
                    prefs: dict[str, Any] = {"autoApprove": True}
                    if mode == "off":
                        prefs["memory"] = False
                    elif mode == "mem0":
                        prefs["memorySource"] = {"app": "mem0"}
                    elif mode == "hs-cloud":
                        ms: dict[str, Any] = {"app": "hindsight"}
                        if rng.random() < 0.5:
                            ms["url"] = "https://api.hindsight.ai/mcp"
                        if rng.random() < 0.4:
                            ms["bankId"] = f"cloud-bank-{step}"
                        prefs["memorySource"] = ms
                    elif mode == "hs-cloud-key":
                        secret = f"hs-secret-{key}-{step}"
                        secrets_this_step.append(secret)
                        ms = {"app": "hindsight", "apiKey": secret}
                        if rng.random() < 0.5:
                            ms["url"] = "https://api.hindsight.ai/mcp"
                        if rng.random() < 0.5:
                            ms["bankId"] = f"ck-bank-{key}-{step}"
                        prefs["memorySource"] = ms
                    elif mode == "hs-local":
                        ms = {
                            "app": "hindsight",
                            "url": f"http://localhost:{8880 + (step % 10)}/mcp",
                        }
                        if rng.random() < 0.7:
                            secret = f"hs-local-{key}-{step}"
                            secrets_this_step.append(secret)
                            ms["apiKey"] = secret
                        if rng.random() < 0.7:
                            ms["bankId"] = f"bank-{key}-{step}"
                        prefs["memorySource"] = ms
                    elif mode == "hs-single":
                        ms = {
                            "app": "hindsight",
                            "url": f"http://localhost:8888/mcp/bank-{key}-{step}/",
                        }
                        if rng.random() < 0.5:
                            secret = f"hs-single-{key}-{step}"
                            secrets_this_step.append(secret)
                            ms["apiKey"] = secret
                        prefs["memorySource"] = ms

                    agent_dir = cfg_dir / "agents" / key
                    agent_dir.mkdir(parents=True, exist_ok=True)
                    (agent_dir / "metadata.json").write_text(
                        json.dumps(
                            {
                                "name": key.title(),
                                "title": "",
                                "description": "",
                                "avatarSeed": key,
                                "avatarHue": None,
                                "avatar": None,
                                "provider": "pi",
                                "model": "local/m",
                                "reasoningEffort": "high",
                                "notifications": True,
                                "skills": [],
                                "mcpServers": [],
                                "files": None,
                                "routines": [],
                                "preferences": prefs,
                            },
                            indent=2,
                        )
                        + "\n",
                        encoding="utf-8",
                    )

                fp_before = load_desired_state(cfg_dir).fingerprint
                format_openbot(config_dir=cfg_dir)
                self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before, f"step={step}")
                self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed, f"step={step}")

                planned = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                rendered = render_plan(planned)
                for secret in secrets_this_step:
                    self.assertNotIn(secret, rendered, f"step={step} leaked apiKey")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents-ws",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                assert_valid_openbot_db_records(self, db_path)

                post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post.operations, (), f"step={step}: {post.operations}")
                self.assertEqual(post.local_fingerprint, post.remote_fingerprint, f"step={step}")

                exp = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertFalse(exp.changed, f"step={step}: export changed after fmt+apply")

                exported_mcp = json.loads((cfg_dir / "mcp.json").read_text(encoding="utf-8"))
                self.assertEqual([m["name"] for m in exported_mcp], ["shared-mcp"], f"step={step}")

                bindings = load_bindings(cfg_dir, data_dir)
                agent_ids = {b.key: b.remote_id for b in bindings if b.resource_type == "agent"}
                conn = sqlite3.connect(db_path)
                db_mcps = {
                    str(row[0]): (str(row[1]), str(row[2]), int(row[3]), str(row[4]), json.loads(str(row[5])))
                    for row in conn.execute(
                        "SELECT mcp_server_id, name, transport, enabled, url, headers_json FROM projection_mcp_servers"
                    ).fetchall()
                }
                conn.close()
                mem_server_ids = {sid for sid in db_mcps if is_agent_memory_app_server_id(sid)}
                expected_mem_ids: set[str] = set()
                for key in agent_keys:
                    meta = json.loads((cfg_dir / "agents" / key / "metadata.json").read_text(encoding="utf-8"))
                    ms_val = meta["preferences"].get("memorySource")
                    if isinstance(ms_val, dict):
                        sid = agent_memory_app_server_id(ms_val["app"], agent_ids[key])
                        expected_mem_ids.add(sid)
                        self.assertIn(sid, db_mcps, f"step={step} missing {sid}")
                        name, transport, enabled, url, headers = db_mcps[sid]
                        acct = agent_memory_app_account_id(agent_ids[key])
                        self.assertEqual(transport, "http")
                        self.assertEqual(enabled, 1)
                        self.assertTrue(url.endswith(f"#account-{acct}"), f"step={step} bad url {url}")
                        if "apiKey" in ms_val:
                            self.assertEqual(
                                headers,
                                [{"key": "Authorization", "value": f"Bearer {ms_val['apiKey']}"}],
                            )
                        else:
                            self.assertEqual(headers, [])
                self.assertEqual(mem_server_ids, expected_mem_ids, f"step={step}")

    def test_server_skill_limit_apply_roundtrip_and_property_transitions(self) -> None:
        password = "apply-skill-limit-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()

            exp0 = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(exp0.changed)

            server_path = cfg_dir / "server.json"
            skill_limit_path = data_dir / SERVER_PREFERENCE_FILES["skillLimit"]
            self.assertFalse(skill_limit_path.exists())

            bad_server = json.loads(server_path.read_text(encoding="utf-8"))
            bad_server["skillLimit"] = {"limit": 512}
            server_path.write_text(json.dumps(bad_server, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PlanError):
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents-ws",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertFalse(skill_limit_path.exists())

            skill_limit_path.write_text(json.dumps({"version": 1, "limit": 999}), encoding="utf-8")
            valid_server = json.loads(server_path.read_text(encoding="utf-8"))
            valid_server["skillLimit"] = {"limit": 64}
            server_path.write_text(json.dumps(valid_server, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents-ws",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertEqual(
                json.loads(skill_limit_path.read_text(encoding="utf-8")),
                {"version": 1, "limit": 64},
            )
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(skill_limit_path.stat().st_mode), 0o600)

            rng = random.Random(20261228)
            choices: tuple[int | None, ...] = (*AGENT_SKILL_LIMITS, None)
            base_server = json.loads(server_path.read_text(encoding="utf-8"))
            for step in range(25):
                picked = rng.choice(choices)
                candidate = copy.deepcopy(base_server)
                if picked is None:
                    candidate.pop("skillLimit", None)
                    expected_limit = DEFAULT_AGENT_SKILL_LIMIT
                else:
                    candidate["skillLimit"] = {"limit": picked}
                    expected_limit = picked
                shuffled_keys = list(candidate.keys())
                rng.shuffle(shuffled_keys)
                server_path.write_text(
                    json.dumps({k: candidate[k] for k in shuffled_keys}, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )

                fp_before = load_desired_state(cfg_dir).fingerprint
                format_openbot(config_dir=cfg_dir)
                self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before, f"step={step}")
                self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed, f"step={step}")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents-ws",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                disk_payload = json.loads(skill_limit_path.read_text(encoding="utf-8"))
                self.assertEqual(set(disk_payload.keys()), {"version", "limit"}, f"step={step}")
                self.assertIs(type(disk_payload["version"]), int, f"step={step}")
                self.assertEqual(disk_payload["version"], 1, f"step={step}")
                self.assertIs(type(disk_payload["limit"]), int, f"step={step}")
                self.assertEqual(disk_payload["limit"], expected_limit, f"step={step}")
                self.assertIn(disk_payload["limit"], AGENT_SKILL_LIMITS, f"step={step}")

                post_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post_plan.operations, (), f"step={step}: {post_plan.operations}")
                self.assertEqual(post_plan.local_fingerprint, post_plan.remote_fingerprint, f"step={step}")

                exp = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertFalse(exp.changed, f"step={step}: export changed after fmt+apply")

    def test_property_channel_assignment_limit_roundtrip_and_default_preservation(self) -> None:
        rng = random.Random(2026122802)
        password = "apply-prop-ch-assignment-limit-pw"
        raw_assignment_choices: tuple[Any, ...] = (None, 1, 8, 16, 32, 64, 0, 65, True, "16")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for step in range(20):
                src_dir = root / f"src-{step}"
                src_dir.mkdir()
                _seed_full_openbot_dir(src_dir, lambda s: _encrypt_host_secret(s, password))

                raw_assignment = (
                    raw_assignment_choices[step]
                    if step < len(raw_assignment_choices)
                    else rng.choice(raw_assignment_choices)
                )
                expected_assignment = (
                    raw_assignment
                    if isinstance(raw_assignment, int)
                    and not isinstance(raw_assignment, bool)
                    and 1 <= raw_assignment <= 64
                    and raw_assignment != 8
                    else None
                )

                src_db = src_dir / OPENBOT_DB_FILENAME
                conn = sqlite3.connect(src_db)
                ch_rec = json.loads(
                    conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
                )
                if raw_assignment is None:
                    ch_rec.pop("assignmentLimit", None)
                else:
                    ch_rec["assignmentLimit"] = raw_assignment
                conn.execute(
                    "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                    (json.dumps(ch_rec),),
                )
                conn.commit()
                conn.close()

                cfg_dir = root / f"cfg-{step}"
                export_openbot(output_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password)
                exported_channels = json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))
                self.assertEqual(len(exported_channels), 1)
                if expected_assignment is None:
                    self.assertNotIn("assignmentLimit", exported_channels[0])
                else:
                    self.assertEqual(exported_channels[0]["assignmentLimit"], expected_assignment)

                self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)
                src_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=src_dir, vault_key=password)
                self.assertEqual(src_plan.operations, ())

                fresh_dir = root / f"fresh-{step}"
                fresh_dir.mkdir()
                create_empty_v73_db(fresh_dir / OPENBOT_DB_FILENAME)
                fresh_cfg = root / f"fresh-cfg-{step}"
                shutil.copytree(cfg_dir, fresh_cfg, ignore=shutil.ignore_patterns(".cache"))

                apply_openbot(
                    config_dir=fresh_cfg,
                    openbot_data_dir=fresh_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / f"agents-{step}",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                assert_valid_openbot_db_records(self, fresh_dir / OPENBOT_DB_FILENAME)

                conn = sqlite3.connect(fresh_dir / OPENBOT_DB_FILENAME)
                applied_rec = json.loads(
                    conn.execute("SELECT channel_json FROM projection_channels").fetchone()[0]
                )
                conn.close()
                if expected_assignment is None:
                    self.assertNotIn("assignmentLimit", applied_rec)
                else:
                    self.assertEqual(applied_rec.get("assignmentLimit"), expected_assignment)

                self.assertEqual(
                    plan_openbot(config_dir=fresh_cfg, openbot_data_dir=fresh_dir, vault_key=password).operations,
                    (),
                )
                reexport = export_openbot(output_dir=fresh_cfg, openbot_data_dir=fresh_dir, vault_key=password)
                self.assertFalse(reexport.changed)

                next_assignment = rng.choice((None, 1, 8, 12, 32, 64))
                desired_channels = json.loads((fresh_cfg / "channels.json").read_text(encoding="utf-8"))
                if next_assignment is None:
                    desired_channels[0].pop("assignmentLimit", None)
                else:
                    desired_channels[0]["assignmentLimit"] = next_assignment
                (fresh_cfg / "channels.json").write_text(
                    json.dumps(desired_channels, indent=2) + "\n",
                    encoding="utf-8",
                )

                apply_openbot(
                    config_dir=fresh_cfg,
                    openbot_data_dir=fresh_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / f"agents-{step}",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
                assert_valid_openbot_db_records(self, fresh_dir / OPENBOT_DB_FILENAME)

                conn = sqlite3.connect(fresh_dir / OPENBOT_DB_FILENAME)
                updated_rec = json.loads(
                    conn.execute("SELECT channel_json FROM projection_channels").fetchone()[0]
                )
                conn.close()
                expected_next = next_assignment if next_assignment not in (None, 8) else None
                if expected_next is None:
                    self.assertNotIn("assignmentLimit", updated_rec)
                else:
                    self.assertEqual(updated_rec.get("assignmentLimit"), expected_next)

                self.assertEqual(
                    plan_openbot(config_dir=fresh_cfg, openbot_data_dir=fresh_dir, vault_key=password).operations,
                    (),
                )

            untouched_dir = root / "untouched-openbot"
            untouched_dir.mkdir()
            _seed_full_openbot_dir(untouched_dir, lambda s: _encrypt_host_secret(s, password))
            untouched_cfg = root / "untouched-cfg"
            export_openbot(output_dir=untouched_cfg, openbot_data_dir=untouched_dir, vault_key=password)

            conn = sqlite3.connect(untouched_dir / OPENBOT_DB_FILENAME)
            ch_row = json.loads(
                conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
            )
            ch_row["assignmentLimit"] = 8
            rev_before = ch_row["revision"]
            conn.execute(
                "UPDATE projection_channels SET channel_json = ? WHERE channel_id = 'ch-1'",
                (json.dumps(ch_row),),
            )
            events_before = conn.execute(
                "SELECT COUNT(*) FROM orchestration_events WHERE aggregate_type = 'channel' AND aggregate_id = 'ch-1'"
            ).fetchone()[0]
            conn.commit()
            conn.close()

            meta_a_path = untouched_cfg / "agents" / "agent-a" / "metadata.json"
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["title"] = "Updated Title Only"
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            untouched_plan = plan_openbot(
                config_dir=untouched_cfg,
                openbot_data_dir=untouched_dir,
                vault_key=password,
            )
            self.assertEqual([(op.resource_type, op.key) for op in untouched_plan.operations], [("agent", "agent-a")])

            apply_openbot(
                config_dir=untouched_cfg,
                openbot_data_dir=untouched_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "untouched-agents",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            conn = sqlite3.connect(untouched_dir / OPENBOT_DB_FILENAME)
            ch_after = json.loads(
                conn.execute("SELECT channel_json FROM projection_channels WHERE channel_id = 'ch-1'").fetchone()[0]
            )
            events_after = conn.execute(
                "SELECT COUNT(*) FROM orchestration_events WHERE aggregate_type = 'channel' AND aggregate_id = 'ch-1'"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(ch_after["revision"], rev_before)
            self.assertEqual(ch_after["assignmentLimit"], 8)
            self.assertEqual(events_after, events_before)

            db_before_invalid = (untouched_dir / OPENBOT_DB_FILENAME).read_bytes()
            channels_path = untouched_cfg / "channels.json"
            bad_channels = json.loads(channels_path.read_text(encoding="utf-8"))
            bad_channels[0]["assignmentLimit"] = 65
            channels_path.write_text(json.dumps(bad_channels, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PlanError) as invalid_ctx:
                apply_openbot(
                    config_dir=untouched_cfg,
                    openbot_data_dir=untouched_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertIn(
                "channels.json[0].assignmentLimit: expected integer between 1 and 64",
                invalid_ctx.exception.errors,
            )
            self.assertEqual((untouched_dir / OPENBOT_DB_FILENAME).read_bytes(), db_before_invalid)

    def test_apply_webhook_routines_create_update_preserve_revoke_reclaim_and_convert(self) -> None:
        password = "apply-webhook-lifecycle-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            cfg_dir = root / "repo-cfg"
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            meta_a_path = cfg_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["routines"].append(
                {
                    "key": "github-pr-hook",
                    "name": "PR Review Hook",
                    "instruction": "Review opened PRs",
                    "active": True,
                    "timezone": "UTC",
                    "webhook": {
                        "eventType": "pull_request",
                        "filters": [{"pointer": "/action", "value": "opened"}],
                    },
                    "limitPolicy": "wait",
                    "missedPolicy": "skip",
                    "runIn": "thread",
                }
            )
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            channels_path = cfg_dir / "channels.json"
            channels = json.loads(channels_path.read_text(encoding="utf-8"))
            channels[0]["routines"].append(
                {
                    "key": "deploy-channel-hook",
                    "name": "Deploy Channel Hook",
                    "instruction": "Post deploy updates",
                    "active": True,
                    "timezone": "UTC",
                    "webhook": {
                        "eventType": "deploy",
                        "filters": [{"pointer": "/env", "value": "prod"}],
                    },
                    "limitPolicy": "skip",
                    "missedPolicy": "run-once",
                }
            )
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

            settings_path = cfg_dir / "settings.json"
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            settings["routineFlows"].append(
                {
                    "routineKey": "github-pr-hook",
                    "fromAgentKey": "agent-a",
                    "toAgentKey": "agent-b",
                    "instruction": "handoff from pr hook",
                }
            )
            settings["routineFlowPositions"].append(
                {"agentKey": "agent-a", "nodeKey": "routine:github-pr-hook", "x": 111.0, "y": 222.0}
            )
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            format_openbot(config_dir=cfg_dir)

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            cache = load_binding_cache(cfg_dir, data_dir)
            wh_by_key = {(b.owner_kind, b.key): b for b in cache.webhook_routines}
            self.assertIn(("agent", "github-pr-hook"), wh_by_key)
            self.assertIn(("channel", "deploy-channel-hook"), wh_by_key)
            agent_wh_binding = wh_by_key[("agent", "github-pr-hook")]
            channel_wh_binding = wh_by_key[("channel", "deploy-channel-hook")]
            self.assertTrue(is_uuid_v4(agent_wh_binding.routine_id))
            self.assertTrue(is_uuid_v4(agent_wh_binding.route_id))
            self.assertTrue(is_uuid_v4(channel_wh_binding.routine_id))
            self.assertTrue(is_uuid_v4(channel_wh_binding.route_id))

            resolver = SafeStorageResolver(password, data_dir=data_dir)
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            try:
                agent_wh_row = conn.execute(
                    "SELECT route_id, event_type, filters_json, secret_ciphertext, url, created_at FROM projection_routine_webhooks WHERE routine_id = ?",
                    (agent_wh_binding.routine_id,),
                ).fetchone()
                channel_wh_row = conn.execute(
                    "SELECT route_id, event_type, filters_json, secret_ciphertext, url, created_at FROM projection_channel_routine_webhooks WHERE routine_id = ?",
                    (channel_wh_binding.routine_id,),
                ).fetchone()
                flow_row = conn.execute(
                    "SELECT from_agent_id, to_agent_id, instruction FROM routine_flow_links WHERE routine_id = ?",
                    (agent_wh_binding.routine_id,),
                ).fetchone()
                pos_row = conn.execute(
                    "SELECT x, y FROM routine_flow_positions WHERE canvas_agent_id = 'agent-a' AND node_key = ?",
                    (f"routine:{agent_wh_binding.routine_id}",),
                ).fetchone()
            finally:
                conn.close()

            self.assertIsNotNone(agent_wh_row)
            self.assertIsNotNone(channel_wh_row)
            self.assertEqual(agent_wh_row[0], agent_wh_binding.route_id)
            self.assertEqual(agent_wh_row[1], "pull_request")
            self.assertEqual(json.loads(agent_wh_row[2]), [{"pointer": "/action", "value": "opened"}])
            self.assertIsNone(agent_wh_row[4])
            agent_secret = resolver.decrypt_base64(agent_wh_row[3], "agent-wh")
            self.assertTrue(agent_secret.startswith(WEBHOOK_SECRET_PREFIX))
            self.assertEqual(len(base64.b64decode(agent_secret[len(WEBHOOK_SECRET_PREFIX):])), 32)
            self.assertEqual(flow_row, ("agent-a", "agent-b", "handoff from pr hook"))
            self.assertEqual(pos_row, (111.0, 222.0))

            self.assertEqual(channel_wh_row[0], channel_wh_binding.route_id)
            self.assertEqual(channel_wh_row[1], "deploy")
            self.assertIsNone(channel_wh_row[4])
            channel_secret = resolver.decrypt_base64(channel_wh_row[3], "channel-wh")
            self.assertTrue(channel_secret.startswith(WEBHOOK_SECRET_PREFIX))
            self.assertEqual(len(base64.b64decode(channel_secret[len(WEBHOOK_SECRET_PREFIX):])), 32)

            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            self.assertFalse(
                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).changed
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "UPDATE projection_routine_webhooks SET url = 'https://relay.example/wh/agent-live' WHERE routine_id = ?",
                (agent_wh_binding.routine_id,),
            )
            conn.execute(
                "UPDATE projection_channel_routine_webhooks SET url = 'https://relay.example/wh/channel-live' WHERE routine_id = ?",
                (channel_wh_binding.routine_id,),
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-wh-paused-unmanaged', 'agent-a', 'Unmanaged Paused', 'Keep untouched', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_webhooks VALUES ('r-wh-paused-unmanaged', 'route-unmanaged-paused', 'custom', '[]', 'dW5tYW5hZ2Vk', 'https://relay.example/wh/unmanaged', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_webhook_receipts VALUES ('rcpt-1', 'agent', ?, 'deliv-1', 'pull_request', 'started', NULL, NULL, '2026-12-05T02:00:00Z')",
                (agent_wh_binding.routine_id,),
            )
            conn.commit()
            conn.close()

            for r in meta_a["routines"]:
                if r["key"] == "github-pr-hook":
                    r["name"] = "PR Review Hook Renamed"
                    r["instruction"] = "Review PRs thoroughly"
                    r["webhook"] = {
                        "eventType": "pull_request",
                        "filters": [
                            {"pointer": "/action", "value": "opened"},
                            {"pointer": "/draft", "value": False},
                        ],
                    }
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            updated_agent_wh = conn.execute(
                "SELECT route_id, event_type, filters_json, secret_ciphertext, url, created_at FROM projection_routine_webhooks WHERE routine_id = ?",
                (agent_wh_binding.routine_id,),
            ).fetchone()
            unmanaged_paused = conn.execute(
                "SELECT route_id, url, secret_ciphertext FROM projection_routine_webhooks WHERE routine_id = 'r-wh-paused-unmanaged'"
            ).fetchone()
            conn.close()
            self.assertEqual(updated_agent_wh[0], agent_wh_row[0])
            self.assertEqual(updated_agent_wh[3], agent_wh_row[3])
            self.assertEqual(updated_agent_wh[4], "https://relay.example/wh/agent-live")
            self.assertEqual(updated_agent_wh[5], agent_wh_row[5])
            self.assertEqual(
                json.loads(updated_agent_wh[2]),
                [{"pointer": "/action", "value": "opened"}, {"pointer": "/draft", "value": False}],
            )
            self.assertEqual(unmanaged_paused, ("route-unmanaged-paused", "https://relay.example/wh/unmanaged", "dW5tYW5hZ2Vk"))

            binding_path(cfg_dir).unlink()
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            rebuilt_cache = load_binding_cache(cfg_dir, data_dir)
            rebuilt_by_key = {(b.owner_kind, b.key): b for b in rebuilt_cache.webhook_routines}
            self.assertEqual(rebuilt_by_key[("agent", "github-pr-hook")].routine_id, agent_wh_binding.routine_id)
            self.assertEqual(rebuilt_by_key[("agent", "github-pr-hook")].route_id, agent_wh_row[0])
            self.assertEqual(rebuilt_by_key[("channel", "deploy-channel-hook")].routine_id, channel_wh_binding.routine_id)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute(
                "UPDATE projection_agent_routines SET active = 0 WHERE routine_id = ?",
                (agent_wh_binding.routine_id,),
            )
            conn.execute(
                "UPDATE projection_channel_routines SET active = 0 WHERE routine_id = ?",
                (channel_wh_binding.routine_id,),
            )
            conn.commit()
            conn.close()

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            reclaimed_agent = conn.execute(
                "SELECT r.active, w.route_id, w.secret_ciphertext, w.url FROM projection_agent_routines r JOIN projection_routine_webhooks w ON w.routine_id = r.routine_id WHERE r.routine_id = ?",
                (agent_wh_binding.routine_id,),
            ).fetchone()
            reclaimed_channel = conn.execute(
                "SELECT r.active, w.route_id, w.secret_ciphertext, w.url FROM projection_channel_routines r JOIN projection_channel_routine_webhooks w ON w.routine_id = r.routine_id WHERE r.routine_id = ?",
                (channel_wh_binding.routine_id,),
            ).fetchone()
            conn.close()
            self.assertEqual(reclaimed_agent, (1, agent_wh_row[0], agent_wh_row[3], "https://relay.example/wh/agent-live"))
            self.assertEqual(reclaimed_channel, (1, channel_wh_row[0], channel_wh_row[3], "https://relay.example/wh/channel-live"))

            for r in meta_a["routines"]:
                if r["key"] == "r-daily":
                    r.pop("schedule")
                    r["webhook"] = {"eventType": "daily_event", "filters": []}
            meta_a["routines"] = [r for r in meta_a["routines"] if r["key"] != "github-pr-hook"]
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            settings["routineFlows"] = [f for f in settings["routineFlows"] if f["routineKey"] != "github-pr-hook"]
            settings["routineFlowPositions"] = [
                p for p in settings["routineFlowPositions"] if p["nodeKey"] != "routine:github-pr-hook"
            ]
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

            for r in channels[0]["routines"]:
                if r["key"] == "deploy-channel-hook":
                    r.pop("webhook")
                    r["schedule"] = {"kind": "daily", "time": "11:00"}
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            revoked = {
                row[0]
                for row in conn.execute("SELECT route_id FROM projection_webhook_route_revocations").fetchall()
            }
            receipts_left = conn.execute(
                "SELECT COUNT(*) FROM projection_webhook_receipts WHERE routine_id = ?",
                (agent_wh_binding.routine_id,),
            ).fetchone()[0]
            converted_daily_wh = conn.execute(
                "SELECT event_type FROM projection_routine_webhooks WHERE routine_id = 'r-daily'"
            ).fetchone()
            converted_daily_trig = conn.execute(
                "SELECT COUNT(*) FROM projection_routine_triggers WHERE routine_id = 'r-daily'"
            ).fetchone()[0]
            converted_ch_trig = conn.execute(
                "SELECT schedule_json FROM projection_channel_routine_triggers WHERE routine_id = 'deploy-channel-hook'"
            ).fetchone()
            conn.close()

            self.assertIn(agent_wh_row[0], revoked)
            self.assertIn(channel_wh_row[0], revoked)
            self.assertEqual(receipts_left, 0)
            self.assertEqual(converted_daily_wh, ("daily_event",))
            self.assertEqual(converted_daily_trig, 0)
            self.assertEqual(json.loads(converted_ch_trig[0]), {"kind": "daily", "time": "11:00"})

            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            r_daily_route = conn.execute(
                "SELECT route_id FROM projection_routine_webhooks WHERE routine_id = 'r-daily'"
            ).fetchone()[0]
            conn.close()

            shutil.rmtree(cfg_dir / AGENTS_DIRNAME / "agent-a")
            channels[0]["members"] = ["agent-b"]
            channels[0]["lead"] = "agent-b"
            channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
            settings["routineFlows"] = []
            settings["routineFlowPositions"] = []
            settings["sidebarSections"] = [
                {
                    **sec,
                    "agentKeys": [k for k in sec.get("agentKeys", []) if k != "agent-a"],
                }
                for sec in settings.get("sidebarSections", [])
            ]
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            vault_path = cfg_dir / "vault.json"
            vault = json.loads(vault_path.read_text(encoding="utf-8"))
            for field_name in ("logins", "cards", "contact_info"):
                for item in vault[field_name]:
                    if isinstance(item.get("agents"), list):
                        item["agents"] = [a for a in item["agents"] if a != "agent-a"]
            vault_path.write_text(json.dumps(vault, indent=2) + "\n", encoding="utf-8")
            wf_path = cfg_dir / "workflows.json"
            wfs = json.loads(wf_path.read_text(encoding="utf-8"))
            for wf in wfs:
                for node in wf["graph"]["nodes"]:
                    if node.get("fields", {}).get("agentId") == "agent-a":
                        node["fields"]["agentId"] = "agent-b"
            wf_path.write_text(json.dumps(wfs, indent=2) + "\n", encoding="utf-8")

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=root / "agents",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            revoked_after_agent_delete = {
                row[0]
                for row in conn.execute("SELECT route_id FROM projection_webhook_route_revocations").fetchall()
            }
            conn.close()
            self.assertIn(r_daily_route, revoked_after_agent_delete)
            self.assertIn("route-unmanaged-paused", revoked_after_agent_delete)

    def test_apply_webhook_enforces_route_limit_and_missing_table_guard(self) -> None:
        password = "apply-webhook-guard-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            for idx in range(64):
                rid = f"r-paused-fill-{idx}"
                conn.execute(
                    "INSERT INTO projection_agent_routines VALUES (?, 'agent-a', ?, 'paused', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')",
                    (rid, f"Paused {idx}"),
                )
                conn.execute(
                    "INSERT INTO projection_routine_webhooks VALUES (?, ?, NULL, '[]', 'ZW5j', NULL, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                    (rid, f"route-fill-{idx}"),
                )
            conn.commit()
            conn.close()

            meta_a_path = cfg_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME
            meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
            meta_a["routines"].append(
                {
                    "key": "over-limit-hook",
                    "name": "Over Limit",
                    "instruction": "Should fail",
                    "active": True,
                    "timezone": "UTC",
                    "webhook": {"eventType": None, "filters": []},
                    "limitPolicy": "wait",
                    "missedPolicy": "skip",
                    "runIn": "chat",
                }
            )
            meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")

            with self.assertRaises(ApplyError) as limit_ctx:
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertIn("exceed OpenBot maximum of 64", str(limit_ctx.exception))

            conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
            conn.execute("DROP TABLE projection_routine_webhooks")
            conn.commit()
            conn.close()

            with self.assertRaises(ApplyError) as missing_ctx:
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertIn("missing projection_routine_webhooks table", str(missing_ctx.exception))

    def test_property_webhook_routines_preserve_identity_across_random_mutations(self) -> None:
        rng = random.Random(20261231)
        password = "prop-webhook-preserve-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            meta_a_path = cfg_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME
            channels_path = cfg_dir / "channels.json"
            resolver = SafeStorageResolver(password, data_dir=data_dir)

            known_agent_identity: dict[str, tuple[str, str, str, str | None]] = {}
            known_channel_identity: dict[str, tuple[str, str, str, str | None]] = {}
            revoked_expected: set[str] = set()

            for step in range(10):
                meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
                channels = json.loads(channels_path.read_text(encoding="utf-8"))

                agent_wh_keys = [f"a-wh-{i}" for i in range(4) if rng.random() < 0.65]
                channel_wh_keys = [f"c-wh-{i}" for i in range(3) if rng.random() < 0.65]

                prev_agent_keys = set(known_agent_identity)
                for removed_key in prev_agent_keys - set(agent_wh_keys):
                    revoked_expected.add(known_agent_identity.pop(removed_key)[1])

                prev_channel_keys = set(known_channel_identity)
                for removed_key in prev_channel_keys - set(channel_wh_keys):
                    revoked_expected.add(known_channel_identity.pop(removed_key)[1])

                meta_a["routines"] = [
                    r for r in meta_a["routines"] if "webhook" not in r
                ] + [
                    {
                        "key": key,
                        "name": f"Agent Hook {key} s{step}",
                        "instruction": f"Handle {key} step {step}",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {
                            "eventType": rng.choice([None, "pull_request", "issue.created"]),
                            "filters": [
                                {"pointer": "/step", "value": step},
                                {"pointer": "/flag", "value": rng.choice([True, False, None, "ok"])},
                            ] if rng.random() < 0.7 else [],
                        },
                        "limitPolicy": rng.choice(["wait", "skip"]),
                        "missedPolicy": rng.choice(["skip", "run-once"]),
                        "runIn": rng.choice(["chat", "thread"]),
                    }
                    for key in agent_wh_keys
                ]
                channels[0]["routines"] = [
                    r for r in channels[0]["routines"] if "webhook" not in r
                ] + [
                    {
                        "key": key,
                        "name": f"Channel Hook {key} s{step}",
                        "instruction": f"Notify {key} step {step}",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {
                            "eventType": rng.choice([None, "deploy", "alert"]),
                            "filters": [{"pointer": "/env", "value": "prod"}] if rng.random() < 0.5 else [],
                        },
                        "limitPolicy": rng.choice(["wait", "skip"]),
                        "missedPolicy": rng.choice(["skip", "run-once"]),
                    }
                    for key in channel_wh_keys
                ]

                meta_a_path.write_text(json.dumps(meta_a, indent=2) + "\n", encoding="utf-8")
                channels_path.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
                format_openbot(config_dir=cfg_dir)

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=root / "agents",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                cache = load_binding_cache(cfg_dir, data_dir)
                by_key = {(b.owner_kind, b.key): b for b in cache.webhook_routines}
                conn = sqlite3.connect(data_dir / OPENBOT_DB_FILENAME)
                try:
                    for key in agent_wh_keys:
                        b = by_key[("agent", key)]
                        row = conn.execute(
                            "SELECT route_id, secret_ciphertext, url FROM projection_routine_webhooks WHERE routine_id = ?",
                            (b.routine_id,),
                        ).fetchone()
                        self.assertIsNotNone(row)
                        current_ident = (b.routine_id, row[0], row[1], row[2])
                        if key in known_agent_identity:
                            self.assertEqual(current_ident, known_agent_identity[key])
                        else:
                            self.assertIsNone(row[2])
                            dec = resolver.decrypt_base64(row[1], f"prop-{key}")
                            self.assertTrue(dec.startswith(WEBHOOK_SECRET_PREFIX))
                            live_url = f"https://relay.example/wh/{row[0]}"
                            conn.execute(
                                "UPDATE projection_routine_webhooks SET url = ? WHERE routine_id = ?",
                                (live_url, b.routine_id),
                            )
                            known_agent_identity[key] = (b.routine_id, row[0], row[1], live_url)
                    for key in channel_wh_keys:
                        b = by_key[("channel", key)]
                        row = conn.execute(
                            "SELECT route_id, secret_ciphertext, url FROM projection_channel_routine_webhooks WHERE routine_id = ?",
                            (b.routine_id,),
                        ).fetchone()
                        self.assertIsNotNone(row)
                        current_ident = (b.routine_id, row[0], row[1], row[2])
                        if key in known_channel_identity:
                            self.assertEqual(current_ident, known_channel_identity[key])
                        else:
                            self.assertIsNone(row[2])
                            dec = resolver.decrypt_base64(row[1], f"prop-{key}")
                            self.assertTrue(dec.startswith(WEBHOOK_SECRET_PREFIX))
                            live_url = f"https://relay.example/wh/{row[0]}"
                            conn.execute(
                                "UPDATE projection_channel_routine_webhooks SET url = ? WHERE routine_id = ?",
                                (live_url, b.routine_id),
                            )
                            known_channel_identity[key] = (b.routine_id, row[0], row[1], live_url)
                    revoked_now = {
                        r[0]
                        for r in conn.execute("SELECT route_id FROM projection_webhook_route_revocations").fetchall()
                    }
                    self.assertTrue(revoked_expected.issubset(revoked_now))
                    conn.commit()
                finally:
                    conn.close()

                self.assertEqual(
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                    (),
                )
                self.assertFalse(
                    export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).changed
                )
