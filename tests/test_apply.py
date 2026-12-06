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
from typing import Any

from openbot_setup.apply import apply_openbot
from openbot_setup.bindings import binding_path, load_bindings
from openbot_setup.constants import (
    DEFAULT_SERVER_PREFERENCES,
    MAX_AGENT_INSTRUCTIONS_CHARS,
    MCP_ACCESS_FILENAME,
    MCP_ACCESS_LEVELS,
    OPENBOT_DB_FILENAME,
    RUN_MARKER_FILENAME,
    SECRET_STORAGE_KEY_FILENAME,
)
from openbot_setup.errors import ApplyCancelled, ApplyError, PlanError
from openbot_setup.export import export_openbot
from openbot_setup.openbot_db_writer import check_openbot_not_running
from openbot_setup.planning import plan_openbot
from openbot_setup.safe_storage import encrypt_obk1_base64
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
            self.assertIn("systemctl --user stop openbot", linux_msg)
            self.assertIn("sudo systemctl stop openbot", linux_msg)
            self.assertIn("pkill -TERM -x openbot", linux_msg)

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
