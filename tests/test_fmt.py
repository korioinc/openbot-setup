from __future__ import annotations

import copy
import io
import json
import os
import random
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from openbot_setup.apply import apply_openbot
from openbot_setup.bindings import write_bindings
from openbot_setup.constants import (
    AGENTS_DIRNAME,
    AGENT_INSTRUCTIONS_FILENAME,
    AGENT_METADATA_FILENAME,
    AGENT_SKILL_LIMITS,
    CONTEXT_COMPACTION_SIZE_MAX_TOKENS,
    CONTEXT_COMPACTION_SIZE_MIN_TOKENS,
    CONTEXT_COMPACTION_SIZE_PROVIDERS,
    DEFAULT_AGENT_SKILL_LIMIT,
    DEFAULT_CONTEXT_COMPACTION_SIZE,
    DEFAULT_SERVER_PREFERENCES,
    MANAGED_EXPORT_FILES,
    OPENBOT_DB_FILENAME,
    SERVER_PREFERENCE_FILES,
    VAULT_FILENAME,
)
from openbot_setup.domain import ResourceBinding
from openbot_setup.errors import PlanError
from openbot_setup.export import export_openbot
from openbot_setup.formatting import canonical_routines, format_openbot
from openbot_setup.local_state import load_desired_state
from openbot_setup.planning import plan_openbot
from openbot_setup.safe_storage import SafeStorageResolver
from test_openbot_db import create_empty_v73_db

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI_BIN = PROJECT_ROOT / "bin" / "openbot-setup"


def _shuffle_dict_keys(value: Any, rng: random.Random) -> Any:
    if isinstance(value, dict):
        keys = list(value.keys())
        rng.shuffle(keys)
        return {k: _shuffle_dict_keys(value[k], rng) for k in keys}
    if isinstance(value, list):
        return [_shuffle_dict_keys(item, rng) for item in value]
    return value


def _write_varied_json(path: Path, payload: Any, rng: random.Random, *, mode: int | None = None) -> None:
    variant = rng.randint(0, 2)
    if variant == 0:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    elif variant == 1:
        text = json.dumps(payload, ensure_ascii=False, indent=4)
    else:
        text = json.dumps(payload, ensure_ascii=True, indent=2) + "\n"
    path.write_text(text, encoding="utf-8")
    if mode is not None and os.name == "posix":
        os.chmod(path, mode)


def _write_minimal_config(cfg_dir: Path) -> None:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "channels.json").write_text("[]\n", encoding="utf-8")
    (cfg_dir / "mcp.json").write_text("[]\n", encoding="utf-8")
    (cfg_dir / "server.json").write_text(
        json.dumps(DEFAULT_SERVER_PREFERENCES, ensure_ascii=False, indent=2) + "\n",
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
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (cfg_dir / "vault.json").write_text(
        json.dumps(
            {"logins": [], "cards": [], "contact_info": [], "api_keys": {}},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (cfg_dir / "workflows.json").write_text("[]\n", encoding="utf-8")
    (cfg_dir / AGENTS_DIRNAME).mkdir(exist_ok=True)


class FormatCliAndPropertyTests(unittest.TestCase):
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

    def test_fmt_help_and_example_directory_is_canonically_formatted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res_help = self._run_cli(["fmt", "--help"], Path(tmp))
            self.assertEqual(res_help.returncode, 0, res_help.stderr)
            self.assertIn("--dir", res_help.stdout)
            self.assertIn("--check", res_help.stdout)
            self.assertIn("-check", res_help.stdout)
            self.assertNotIn("--openbot-dir", res_help.stdout)
            self.assertNotIn("--vault-key", res_help.stdout)

            res_example = self._run_cli(
                ["fmt", "--check", "--dir", str(PROJECT_ROOT / "example")],
                Path(tmp),
            )
            self.assertEqual(res_example.returncode, 0, res_example.stderr)
            self.assertIn("is already formatted.", res_example.stdout)

    def test_fmt_and_check_metadata_skills_order_offline_preserves_modes_and_untouched_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            _write_minimal_config(cfg_dir)

            (cfg_dir / "mcp.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "",
                            "name": "github-opgg",
                            "transport": "stdio",
                            "enabled": True,
                            "command": "github-mcp",
                            "args": [],
                            "env": [],
                            "envPassthrough": [],
                            "workingDirectory": "",
                            "url": "",
                            "headers": [],
                            "allowAllAgents": False,
                        },
                        {
                            "id": "",
                            "name": "datadog-opgg",
                            "transport": "stdio",
                            "enabled": True,
                            "command": "datadog-mcp",
                            "args": [],
                            "env": [],
                            "envPassthrough": [],
                            "workingDirectory": "",
                            "url": "",
                            "headers": [],
                            "allowAllAgents": False,
                        },
                    ],
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "vault.json").write_text(
                json.dumps(
                    {
                        "logins": [],
                        "cards": [],
                        "contact_info": [],
                        "api_keys": {
                            "ALPHA_KEY": "alpha-secret",
                            "ZETA_KEY": "zeta-secret",
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            for slug in ("use-slack", "opgg-mention-briefing", "linear-work-management", "linear-high-todos"):
                sdir = cfg_dir / "skills" / "_opgg" / slug
                sdir.mkdir(parents=True, exist_ok=True)
                (sdir / "SKILL.md").write_text(f"# {slug}\n", encoding="utf-8")

            alpha_dir = cfg_dir / AGENTS_DIRNAME / "agent-alpha"
            alpha_dir.mkdir(parents=True)
            alpha_meta_path = alpha_dir / AGENT_METADATA_FILENAME
            alpha_meta_path.write_text(
                json.dumps(
                    {
                        "preferences": {
                            "autoApprove": True,
                            "folderCount": 2,
                            "apiKeyNames": ["ZETA_KEY", "ALPHA_KEY"],
                            "pinned": True,
                            "computerUse": True,
                            "access": "full",
                        },
                        "name": "OP.GG 디승패처",
                        "title": "슬랙 브리핑 및 리니어 분류",
                        "description": "슬랙 멘션과 리니어 작업을 분류한다.",
                        "avatarSeed": "seed-alpha",
                        "avatarHue": 215,
                        "avatar": None,
                        "provider": "pi",
                        "model": "local/gpt-6.2-sol",
                        "reasoningEffort": "medium",
                        "notifications": True,
                        "mcpServers": ["github-opgg", "datadog-opgg"],
                        "skills": [
                            "use-slack",
                            "opgg-mention-briefing",
                            "linear-work-management",
                            "linear-high-todos",
                        ],
                        "files": None,
                        "routines": [
                            {
                                "key": "routine-ko",
                                "name": "슬랙 72시간 멘션 브리핑",
                                "instruction": "한국어 요약 출력",
                                "active": True,
                                "timezone": "Asia/Seoul",
                                "schedule": {"kind": "daily", "time": "09:00"},
                                "limitPolicy": "wait",
                                "missedPolicy": "run-once",
                                "runIn": "thread",
                            }
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            alpha_instr_path = alpha_dir / AGENT_INSTRUCTIONS_FILENAME
            alpha_instr_path.write_text("# 지침\n유지됨\n", encoding="utf-8")

            beta_dir = cfg_dir / AGENTS_DIRNAME / "agent-beta"
            beta_dir.mkdir(parents=True)
            beta_meta_path = beta_dir / AGENT_METADATA_FILENAME
            beta_meta_path.write_text(
                json.dumps(
                    {
                        "name": "Beta Agent",
                        "title": "Beta",
                        "description": "Beta desc",
                        "avatarSeed": "seed-beta",
                        "avatarHue": 100,
                        "avatar": None,
                        "provider": "pi",
                        "model": "local/gpt-6.2-sol",
                        "reasoningEffort": "high",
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
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            readme_path = cfg_dir / "README.md"
            readme_path.write_text("# unmanaged\n", encoding="utf-8")
            cached_skill_path = cfg_dir / "skills" / ".cache" / "agent-alpha" / "skills" / "local-skill" / "SKILL.md"
            cached_skill_path.parent.mkdir(parents=True)
            cached_skill_path.write_text("# cached\n", encoding="utf-8")
            write_bindings(
                cfg_dir,
                root / "missing-openbot-data",
                (ResourceBinding("agent", "agent-alpha", "agent-a", "OP.GG 디승패처"),),
                managed_skills={"agent-alpha": ("linear-high-todos",)},
            )

            if os.name == "posix":
                os.chmod(alpha_meta_path, 0o644)
                os.chmod(beta_meta_path, 0o644)
                os.chmod(cfg_dir / "vault.json", 0o600)

            untouched_paths = (
                beta_meta_path,
                alpha_instr_path,
                cfg_dir / "channels.json",
                cfg_dir / "vault.json",
                readme_path,
                cached_skill_path,
                cfg_dir / ".cache" / "bindings.json",
            )
            before_mtimes = {p: p.stat().st_mtime_ns for p in untouched_paths}
            before_bytes = {p: p.read_bytes() for p in untouched_paths}
            alpha_before = alpha_meta_path.read_bytes()

            offline_env = {
                "OPENBOT_DATA_DIR": str(root / "does-not-exist"),
                "OPENBOT_VAULT_KEY": "",
            }
            for check_flag in ("--check", "-check"):
                res_check = self._run_cli(["fmt", check_flag, "--dir", str(cfg_dir)], root, env_extra=offline_env)
                self.assertEqual(res_check.returncode, 3, res_check.stderr)
                self.assertEqual(res_check.stdout.splitlines(), ["agents/agent-alpha/metadata.json"])
                self.assertIn("Run 'openbot-setup fmt' to fix.", res_check.stderr)
                self.assertEqual(alpha_meta_path.read_bytes(), alpha_before)

            res_fmt = self._run_cli(["fmt", "--dir", str(cfg_dir)], root, env_extra=offline_env)
            self.assertEqual(res_fmt.returncode, 0, res_fmt.stderr)
            self.assertEqual(
                res_fmt.stdout.splitlines(),
                [
                    "agents/agent-alpha/metadata.json",
                    f"OpenBot config formatted in {cfg_dir.resolve()} (1 updated).",
                ],
            )

            alpha_text = alpha_meta_path.read_text(encoding="utf-8")
            self.assertIn("OP.GG 디승패처", alpha_text)
            self.assertIn("슬랙 72시간 멘션 브리핑", alpha_text)
            self.assertNotIn("\\uc2ac", alpha_text)
            alpha_parsed = json.loads(alpha_text)
            self.assertEqual(
                alpha_parsed["skills"],
                [
                    "linear-high-todos",
                    "linear-work-management",
                    "opgg-mention-briefing",
                    "use-slack",
                ],
            )
            self.assertEqual(alpha_parsed["mcpServers"], ["datadog-opgg", "github-opgg"])
            self.assertEqual(alpha_parsed["preferences"]["apiKeyNames"], ["ALPHA_KEY", "ZETA_KEY"])
            self.assertEqual(alpha_parsed["preferences"]["folderCount"], 2)
            self.assertEqual(
                list(alpha_parsed["preferences"].keys()),
                ["access", "computerUse", "pinned", "autoApprove", "apiKeyNames", "folderCount"],
            )

            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(alpha_meta_path.stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE((cfg_dir / "vault.json").stat().st_mode), 0o600)

            for p in untouched_paths:
                self.assertEqual(p.read_bytes(), before_bytes[p], str(p))
                self.assertEqual(p.stat().st_mtime_ns, before_mtimes[p], str(p))

            res_recheck = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], root, env_extra=offline_env)
            self.assertEqual(res_recheck.returncode, 0, res_recheck.stderr)
            self.assertIn("is already formatted.", res_recheck.stdout)

            res_refmt = self._run_cli(["fmt", "--dir", str(cfg_dir)], root, env_extra=offline_env)
            self.assertEqual(res_refmt.returncode, 0, res_refmt.stderr)
            self.assertIn("is already formatted.", res_refmt.stdout)

    def test_fmt_canonicalizes_all_managed_files_and_preserves_ordered_collections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            _write_minimal_config(cfg_dir)

            for slug in ("s-zeta", "s-alpha"):
                sdir = cfg_dir / "skills" / slug
                sdir.mkdir(parents=True, exist_ok=True)
                (sdir / "SKILL.md").write_text(f"# {slug}\n", encoding="utf-8")

            for agent_key, agent_name in (("agent-a", "Agent A"), ("agent-b", "Agent B")):
                adir = cfg_dir / AGENTS_DIRNAME / agent_key
                adir.mkdir(parents=True)
                payload: dict[str, Any] = {
                    "preferences": {
                        "autoApprove": True,
                        "pinned": False,
                        "apiKeyNames": ["Z_KEY", "A_KEY"] if agent_key == "agent-a" else [],
                    },
                    "routines": [
                        {
                            "key": f"{agent_key}-z",
                            "name": "Z",
                            "instruction": "Run Z",
                            "active": True,
                            "timezone": "UTC",
                            "schedule": {"kind": "daily", "time": "10:00"},
                        },
                        {
                            "key": f"{agent_key}-a",
                            "name": "A",
                            "instruction": "Run A",
                            "timezone": "UTC",
                            "schedule": {"kind": "daily", "time": "08:00"},
                        },
                    ],
                    "skills": ["s-zeta", "s-alpha"] if agent_key == "agent-a" else [],
                    "mcpServers": ["z-mcp", "a-mcp"] if agent_key == "agent-a" else [],
                    "name": agent_name,
                    "title": "",
                    "description": "",
                    "avatarSeed": f"seed-{agent_key}",
                    "avatarHue": 42,
                    "provider": "pi",
                    "model": "local/model",
                    "reasoningEffort": "high",
                }
                (adir / AGENT_METADATA_FILENAME).write_text(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )

            (cfg_dir / "channels.json").write_text(
                json.dumps(
                    [
                        {
                            "pinned": False,
                            "routines": [
                                {
                                    "key": "cr-z",
                                    "name": "Z",
                                    "instruction": "Z",
                                    "timezone": "UTC",
                                    "schedule": {"kind": "daily", "time": "11:00"},
                                },
                                {
                                    "key": "cr-a",
                                    "name": "A",
                                    "instruction": "A",
                                    "active": True,
                                    "timezone": "UTC",
                                    "schedule": {"kind": "daily", "time": "09:00"},
                                },
                            ],
                            "key": "ch-zeta",
                            "name": "zeta",
                            "members": ["agent-b", "agent-a"],
                            "lead": "agent-b",
                        },
                        {
                            "key": "ch-alpha",
                            "name": "alpha",
                            "members": ["agent-a"],
                            "lead": None,
                            "pinned": True,
                            "routines": [],
                        },
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )

            (cfg_dir / "mcp.json").write_text(
                json.dumps(
                    [
                        {
                            "allowAllAgents": False,
                            "name": "z-mcp",
                            "transport": "stdio",
                            "enabled": True,
                            "command": "z-cmd",
                            "args": ["--z", "--a"],
                            "id": "stale-id",
                        },
                        {
                            "name": "a-mcp",
                            "transport": "stdio",
                            "enabled": True,
                            "command": "a-cmd",
                            "allowAllAgents": False,
                        },
                    ],
                    ensure_ascii=False,
                    indent=4,
                ),
                encoding="utf-8",
            )

            server_raw = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
            server_raw["modelVisibility"] = [
                {"provider": "zeta", "hidden": ["m2", "m1", "m2"]},
                {"provider": "alpha", "hidden": ["a2", "a1"]},
            ]
            (cfg_dir / "server.json").write_text(
                json.dumps(dict(reversed(list(server_raw.items()))), separators=(",", ":")),
                encoding="utf-8",
            )

            (cfg_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "cleared": [],
                        "routineFlowPositions": [],
                        "routineFlows": [
                            {
                                "routineKey": "agent-a-z",
                                "fromAgentKey": "agent-a",
                                "toAgentKey": "agent-b",
                                "instruction": "z",
                            },
                            {
                                "routineKey": "agent-a-a",
                                "fromAgentKey": "agent-a",
                                "toAgentKey": "agent-b",
                                "instruction": "a",
                            },
                        ],
                        "sidebarSections": [
                            {
                                "name": "Zeta",
                                "parent": None,
                                "channelKeys": ["ch-zeta", "ch-alpha"],
                                "agentKeys": ["agent-b", "agent-a"],
                            },
                            {
                                "name": "Alpha",
                                "agentKeys": [],
                                "channelKeys": [],
                            },
                        ],
                        "customAgents": [
                            {
                                "id": "z-cli",
                                "name": "Z CLI",
                                "command": "z",
                                "args": ["--two", "--one"],
                                "envNames": ["Z_ENV", "A_ENV"],
                                "env": {"Z_VAR": "2", "A_VAR": "1"},
                            },
                            {
                                "id": "a-cli",
                                "name": "A CLI",
                                "command": "a",
                                "args": [],
                                "envNames": [],
                                "env": {},
                            },
                        ],
                        "customProviders": [
                            {
                                "id": "z-prov",
                                "name": "Z",
                                "baseUrl": "http://z.example/v1",
                                "apiKey": "",
                                "models": [],
                                "headers": [],
                                "harness": "opencode",
                            },
                            {
                                "id": "a-prov",
                                "name": "A",
                                "baseUrl": "http://a.example/v1",
                                "apiKey": "sk-a",
                                "models": [{"id": "m1"}],
                                "harness": "pi",
                            },
                        ],
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )

            (cfg_dir / "vault.json").write_text(
                json.dumps(
                    {
                        "api_keys": {"Z_KEY": "z", "A_KEY": "a"},
                        "contact_info": [],
                        "cards": [],
                        "logins": [
                            {"id": "l-z", "website": "https://z.example"},
                            {"id": "l-a", "website": "https://a.example"},
                        ],
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )

            (cfg_dir / "workflows.json").write_text(
                json.dumps(
                    [
                        {
                            "format": 1,
                            "title": "Zeta Flow",
                            "graph": {
                                "strokes": [],
                                "edges": [
                                    {"id": "e2", "from": "n2", "to": "n1", "type": "text"},
                                    {"id": "e1", "from": "n1", "to": "n2", "type": "text"},
                                ],
                                "nodes": [
                                    {
                                        "id": "n2",
                                        "kind": "agent",
                                        "at": {"y": 2, "x": 1},
                                        "size": {"font": 14, "height": 20, "width": 10},
                                        "fields": {"agentId": "agent-b"},
                                    },
                                    {
                                        "id": "n1",
                                        "kind": "trigger",
                                        "at": {"x": 0, "y": 0},
                                        "size": {},
                                        "fields": {},
                                    },
                                ],
                            },
                        },
                        {
                            "title": "Alpha Flow",
                            "graph": {"nodes": [], "edges": [], "strokes": []},
                            "format": 1,
                        },
                    ],
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )

            fp_before = load_desired_state(cfg_dir).fingerprint
            res = format_openbot(config_dir=cfg_dir)
            self.assertEqual(
                res.changed_files,
                (
                    "agents/agent-a/metadata.json",
                    "agents/agent-b/metadata.json",
                    "channels.json",
                    "mcp.json",
                    "server.json",
                    "settings.json",
                    "vault.json",
                    "workflows.json",
                ),
            )
            self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before)

            meta_a = json.loads((cfg_dir / AGENTS_DIRNAME / "agent-a" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(meta_a["skills"], ["s-alpha", "s-zeta"])
            self.assertEqual(meta_a["mcpServers"], ["a-mcp", "z-mcp"])
            self.assertEqual([r["key"] for r in meta_a["routines"]], ["agent-a-a", "agent-a-z"])
            self.assertEqual([r["active"] for r in meta_a["routines"]], [True, True])
            self.assertNotIn("oneTimeRoutines", meta_a)
            self.assertEqual(meta_a["routines"][0]["limitPolicy"], "wait")
            self.assertEqual(meta_a["routines"][0]["missedPolicy"], "skip")
            self.assertEqual(meta_a["routines"][0]["runIn"], "chat")
            self.assertEqual(meta_a["preferences"]["apiKeyNames"], ["A_KEY", "Z_KEY"])
            self.assertNotIn("pinned", meta_a["preferences"])

            meta_b = json.loads((cfg_dir / AGENTS_DIRNAME / "agent-b" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8"))
            self.assertNotIn("oneTimeRoutines", meta_b)
            self.assertNotIn("apiKeyNames", meta_b["preferences"])

            channels = json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))
            self.assertEqual([c["key"] for c in channels], ["ch-alpha", "ch-zeta"])
            self.assertEqual(channels[1]["members"], ["agent-b", "agent-a"])
            self.assertEqual([r["key"] for r in channels[1]["routines"]], ["cr-a", "cr-z"])
            self.assertEqual([r["active"] for r in channels[1]["routines"]], [True, True])
            self.assertNotIn("pinned", channels[1])
            self.assertNotIn("oneTimeRoutines", channels[1])

            mcp = json.loads((cfg_dir / "mcp.json").read_text(encoding="utf-8"))
            self.assertEqual([m["name"] for m in mcp], ["z-mcp", "a-mcp"])
            self.assertEqual(mcp[0]["id"], "")
            self.assertEqual(mcp[0]["args"], ["--z", "--a"])

            server = json.loads((cfg_dir / "server.json").read_text(encoding="utf-8"))
            self.assertEqual(
                server["modelVisibility"],
                [
                    {"provider": "alpha", "hidden": ["a1", "a2"]},
                    {"provider": "zeta", "hidden": ["m1", "m2"]},
                ],
            )
            self.assertEqual(list(server.keys()), list(DEFAULT_SERVER_PREFERENCES.keys()))

            settings = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual([p["id"] for p in settings["customProviders"]], ["z-prov", "a-prov"])
            self.assertNotIn("harness", settings["customProviders"][0])
            self.assertIsNone(settings["customProviders"][0]["apiKey"])
            self.assertFalse(settings["customProviders"][0]["needsApiKey"])
            self.assertEqual([a["id"] for a in settings["customAgents"]], ["z-cli", "a-cli"])
            self.assertEqual(list(settings["customAgents"][0]["env"].keys()), ["A_VAR", "Z_VAR"])
            self.assertEqual([s["name"] for s in settings["sidebarSections"]], ["Alpha", "Zeta"])
            self.assertNotIn("parent", settings["sidebarSections"][1])
            self.assertEqual(settings["sidebarSections"][1]["agentKeys"], ["agent-a", "agent-b"])
            self.assertEqual(settings["sidebarSections"][1]["channelKeys"], ["ch-alpha", "ch-zeta"])
            self.assertEqual([f["routineKey"] for f in settings["routineFlows"]], ["agent-a-a", "agent-a-z"])
            self.assertNotIn("routineFlowPositions", settings)

            vault = json.loads((cfg_dir / "vault.json").read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in vault["logins"]], ["l-z", "l-a"])
            self.assertEqual(list(vault["api_keys"].keys()), ["A_KEY", "Z_KEY"])

            workflows = json.loads((cfg_dir / "workflows.json").read_text(encoding="utf-8"))
            self.assertEqual([w["title"] for w in workflows], ["Alpha Flow", "Zeta Flow"])
            self.assertEqual(list(workflows[1].keys()), ["title", "graph", "format"])
            self.assertEqual([n["id"] for n in workflows[1]["graph"]["nodes"]], ["n2", "n1"])
            self.assertEqual([e["id"] for e in workflows[1]["graph"]["edges"]], ["e2", "e1"])
            self.assertEqual(
                list(workflows[1]["graph"]["nodes"][0]["size"].keys()),
                ["width", "height", "font"],
            )
            self.assertNotIn("size", workflows[1]["graph"]["nodes"][1])

            for rel in MANAGED_EXPORT_FILES:
                self.assertTrue((cfg_dir / rel).read_text(encoding="utf-8").endswith("\n"))
            self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)

            meta_b["routines"].append(
                {
                    "key": "agent-b-disallowed-once",
                    "name": "Disallowed Once",
                    "instruction": "Reject once routine",
                    "timezone": "UTC",
                    "schedule": {"kind": "once", "date": "2026-12-22", "time": "09:00"},
                }
            )
            (cfg_dir / AGENTS_DIRNAME / "agent-b" / AGENT_METADATA_FILENAME).write_text(
                json.dumps(meta_b),
                encoding="utf-8",
            )
            with self.assertRaises(PlanError) as once_ctx:
                format_openbot(config_dir=cfg_dir)
            self.assertIn("one-time routines", str(once_ctx.exception))

            meta_b["routines"] = [r for r in meta_b["routines"] if r["key"] != "agent-b-disallowed-once"]
            meta_b["routines"].append(
                {
                    "key": "agent-b-disallowed-inactive",
                    "name": "Disallowed Inactive",
                    "instruction": "Reject inactive routine",
                    "active": False,
                    "timezone": "UTC",
                    "schedule": {"kind": "daily", "time": "09:00"},
                }
            )
            (cfg_dir / AGENTS_DIRNAME / "agent-b" / AGENT_METADATA_FILENAME).write_text(
                json.dumps(meta_b),
                encoding="utf-8",
            )
            with self.assertRaises(PlanError) as inactive_ctx:
                format_openbot(config_dir=cfg_dir)
            self.assertIn("inactive routines", str(inactive_ctx.exception))

            meta_b["routines"] = [r for r in meta_b["routines"] if r["key"] != "agent-b-disallowed-inactive"]
            (cfg_dir / AGENTS_DIRNAME / "agent-b" / AGENT_METADATA_FILENAME).write_text(
                json.dumps(meta_b),
                encoding="utf-8",
            )
            settings["routineFlowPositions"] = [
                {"agentKey": "agent-b", "nodeKey": "routine:agent-b-z", "x": 20, "y": 30},
                {"agentKey": "agent-a", "nodeKey": "routine:agent-a-z", "x": 10, "y": 15},
            ]
            (cfg_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
            res_second = format_openbot(config_dir=cfg_dir)
            self.assertEqual(
                res_second.changed_files,
                ("agents/agent-b/metadata.json", "settings.json"),
            )
            meta_b_after = json.loads(
                (cfg_dir / AGENTS_DIRNAME / "agent-b" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8")
            )
            self.assertEqual([r["key"] for r in meta_b_after["routines"]], ["agent-b-a", "agent-b-z"])
            self.assertNotIn("oneTimeRoutines", meta_b_after)
            settings_after = json.loads((cfg_dir / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [(p["agentKey"], p["nodeKey"]) for p in settings_after["routineFlowPositions"]],
                [("agent-a", "routine:agent-a-z"), ("agent-b", "routine:agent-b-z")],
            )

    def test_canonical_routines_filters_one_time_and_inactive_entries(self) -> None:
        raw_routines = [
            {
                "key": "r-z",
                "name": "Active Explicit",
                "instruction": "Run Z",
                "active": True,
                "timezone": "UTC",
                "schedule": {"kind": "daily", "time": "09:00"},
            },
            {
                "key": "r-a",
                "name": "Active Default",
                "instruction": "Run A",
                "timezone": "UTC",
                "schedule": {"kind": "weekly", "weekday": 1, "time": "08:00"},
            },
            {
                "key": "r-paused",
                "name": "Paused Callback",
                "instruction": "Manual local completion event",
                "active": False,
                "timezone": "UTC",
                "schedule": {"kind": "daily", "time": "09:00"},
            },
            {
                "key": "r-once",
                "name": "Once Reminder",
                "instruction": "Remind once",
                "active": True,
                "timezone": "UTC",
                "schedule": {"kind": "once", "date": "2026-12-25", "time": "09:00"},
            },
        ]
        agent_out = canonical_routines(raw_routines, is_agent=True)
        self.assertEqual([(r["key"], r["active"], r["runIn"]) for r in agent_out], [
            ("r-a", True, "chat"),
            ("r-z", True, "chat"),
        ])
        channel_out = canonical_routines(raw_routines, is_agent=False)
        self.assertEqual([(r["key"], r["active"]) for r in channel_out], [
            ("r-a", True),
            ("r-z", True),
        ])
        self.assertTrue(all("runIn" not in r for r in channel_out))

    def test_fmt_rejects_invalid_config_and_symlinks_with_exit_code_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "cfg"
            _write_minimal_config(cfg_dir)

            sdir = cfg_dir / "skills" / "known-skill"
            sdir.mkdir(parents=True)
            (sdir / "SKILL.md").write_text("# known\n", encoding="utf-8")

            agent_dir = cfg_dir / AGENTS_DIRNAME / "agent-a"
            agent_dir.mkdir(parents=True)
            meta_path = agent_dir / AGENT_METADATA_FILENAME
            valid_meta = {
                "name": "Agent A",
                "title": "A",
                "description": "Desc",
                "avatarSeed": "seed-a",
                "avatarHue": 10,
                "avatar": None,
                "provider": "pi",
                "model": "local/model",
                "reasoningEffort": "medium",
                "notifications": True,
                "skills": ["known-skill"],
                "mcpServers": [],
                "files": None,
                "routines": [],
                "preferences": {"autoApprove": True},
            }
            meta_bytes = (json.dumps(valid_meta, indent=2) + "\n").encode("utf-8")
            meta_path.write_bytes(meta_bytes)

            channels_path = cfg_dir / "channels.json"
            channels_path.write_text("{broken json", encoding="utf-8")
            res_bad_json = self._run_cli(["fmt", "--dir", str(cfg_dir)], root)
            self.assertEqual(res_bad_json.returncode, 1)
            self.assertIn("error:", res_bad_json.stderr)
            self.assertEqual(channels_path.read_text(encoding="utf-8"), "{broken json")
            channels_path.write_text("[]\n", encoding="utf-8")

            server_path = cfg_dir / "server.json"
            saved_server = server_path.read_bytes()
            server_path.unlink()
            res_missing = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], root)
            self.assertEqual(res_missing.returncode, 1)
            self.assertIn("error:", res_missing.stderr)
            server_path.write_bytes(saved_server)

            for bad_skills in (["known-skill", "known-skill"], ["unknown-skill"]):
                bad_payload = {**valid_meta, "skills": bad_skills}
                raw = (json.dumps(bad_payload, indent=2) + "\n").encode("utf-8")
                meta_path.write_bytes(raw)
                res_bad_skill = self._run_cli(["fmt", "--dir", str(cfg_dir)], root)
                self.assertEqual(res_bad_skill.returncode, 1)
                self.assertIn("error:", res_bad_skill.stderr)
                self.assertEqual(meta_path.read_bytes(), raw)
            meta_path.write_bytes(meta_bytes)

            outside_channels = root / "outside-channels.json"
            outside_channels.write_text("[]", encoding="utf-8")
            channels_path.unlink()
            channels_path.symlink_to(outside_channels)
            res_sym_ch = self._run_cli(["fmt", "--dir", str(cfg_dir)], root)
            self.assertEqual(res_sym_ch.returncode, 1)
            self.assertIn("error:", res_sym_ch.stderr)
            self.assertEqual(outside_channels.read_text(encoding="utf-8"), "[]")
            channels_path.unlink()
            channels_path.write_text("[]\n", encoding="utf-8")

            outside_meta = root / "outside-meta.json"
            outside_meta.write_bytes(meta_bytes)
            meta_path.unlink()
            meta_path.symlink_to(outside_meta)
            res_sym_meta = self._run_cli(["fmt", "--dir", str(cfg_dir)], root)
            self.assertEqual(res_sym_meta.returncode, 1)
            self.assertIn("error:", res_sym_meta.stderr)
            self.assertEqual(outside_meta.read_bytes(), meta_bytes)
            meta_path.unlink()
            meta_path.write_bytes(meta_bytes)

            legacy_path = cfg_dir / "agents.json"
            legacy_path.write_text("[]\n", encoding="utf-8")
            res_legacy = self._run_cli(["fmt", "--check", "--dir", str(cfg_dir)], root)
            self.assertEqual(res_legacy.returncode, 1)
            self.assertIn("error:", res_legacy.stderr)

    def test_randomized_fmt_apply_export_byte_for_byte_convergence_property(self) -> None:
        rng = random.Random(20261207)
        password = "fmt-prop-vault-password"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            create_empty_v73_db(data_dir / OPENBOT_DB_FILENAME)
            storage = SafeStorageResolver(password, data_dir=data_dir)
            (data_dir / VAULT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "record": storage.encrypt_base64(
                            '{"logins":[],"cards":[],"contacts":[],"apiKeys":[]}',
                            VAULT_FILENAME,
                        ),
                    }
                ),
                encoding="utf-8",
            )

            cfg_dir = root / "cfg"
            _write_minimal_config(cfg_dir)
            all_skills = ("skill-gamma", "skill-alpha", "skill-beta")
            for slug in all_skills:
                sdir = cfg_dir / "skills" / "shared" / slug
                sdir.mkdir(parents=True)
                (sdir / "SKILL.md").write_text(f"# {slug}\n", encoding="utf-8")

            all_agent_keys = ("delta-bot", "alpha-bot", "gamma-bot", "beta-bot")
            all_channel_keys = ("ch-zeta", "ch-alpha", "ch-mid")
            all_mcp_names = ("z-mcp", "a-mcp", "m-mcp")
            all_api_keys = ("Z_TOKEN", "A_TOKEN", "M_TOKEN")
            all_wf_titles = ("Zeta WF", "Alpha WF", "Mid WF")

            for step in range(25):
                agents_root = cfg_dir / AGENTS_DIRNAME
                for existing in list(agents_root.iterdir()):
                    if existing.is_dir():
                        for sub in sorted(existing.rglob("*"), reverse=True):
                            if sub.is_file():
                                sub.unlink()
                            elif sub.is_dir():
                                sub.rmdir()
                        existing.rmdir()

                active_agents = rng.sample(all_agent_keys, rng.randint(1, len(all_agent_keys)))
                active_mcps = rng.sample(all_mcp_names, rng.randint(0, len(all_mcp_names)))
                active_api_keys = rng.sample(all_api_keys, rng.randint(0, len(all_api_keys)))

                mcp_entries: list[dict[str, Any]] = []
                allow_all_by_mcp: dict[str, bool] = {}
                for m_name in active_mcps:
                    allow_all = rng.choice((True, False))
                    allow_all_by_mcp[m_name] = allow_all
                    is_http = rng.choice((True, False))
                    mcp_entries.append(
                        {
                            "id": rng.choice(("", "stale-id")),
                            "name": m_name,
                            "transport": "http" if is_http else "stdio",
                            "enabled": rng.choice((True, False)),
                            "command": "" if is_http else m_name,
                            "args": [] if is_http else ["--z", "--a"],
                            "env": [{"key": "ENV_K", "value": f"v-{step}"}] if rng.random() < 0.5 else [],
                            "envPassthrough": ["PATH"] if rng.random() < 0.4 else [],
                            "workingDirectory": "/tmp" if rng.random() < 0.3 else "",
                            "url": "http://127.0.0.1:8080/mcp" if is_http else "",
                            "headers": [{"key": "X-Api", "value": f"h-{step}"}] if is_http else [],
                            "allowAllAgents": allow_all,
                        }
                    )

                routine_keys_by_agent: dict[str, list[str]] = {}
                all_recurring_keys: list[str] = []
                for idx, a_key in enumerate(active_agents):
                    a_skills = rng.sample(all_skills, rng.randint(0, len(all_skills)))
                    restricted_mcps = [m for m in active_mcps if not allow_all_by_mcp[m]]
                    a_mcps = rng.sample(restricted_mcps, rng.randint(0, len(restricted_mcps)))
                    a_api_keys = rng.sample(active_api_keys, rng.randint(0, len(active_api_keys)))

                    r_keys = [f"{a_key}-r2", f"{a_key}-r1"] if rng.random() < 0.7 else [f"{a_key}-r1"]
                    rng.shuffle(r_keys)
                    routine_keys_by_agent[a_key] = r_keys
                    all_recurring_keys.extend(r_keys)
                    routines = [
                        {
                            "key": rk,
                            "name": f"Routine {rk} {step}",
                            "instruction": f"Run {rk}",
                            **({"active": True} if rng.choice((True, False)) else {}),
                            "timezone": rng.choice(("UTC", "Asia/Seoul")),
                            "schedule": {"kind": "daily", "time": "09:00"},
                            "limitPolicy": rng.choice(("wait", "skip")),
                            "missedPolicy": rng.choice(("skip", "run-once")),
                            "runIn": rng.choice(("chat", "thread")),
                        }
                        for rk in r_keys
                    ]

                    prefs: dict[str, Any] = {
                        "access": rng.choice(("full", "restricted")),
                        "computerUse": rng.choice((True, False)),
                        "allowAutomation": rng.choice((True, False)),
                        "allowNewChat": rng.choice((True, False)),
                        "quickAcknowledgement": rng.choice((True, False)),
                        "autoApprove": rng.choice((True, False)),
                    }
                    if rng.random() < 0.4:
                        prefs["memory"] = False
                    if rng.random() < 0.4:
                        prefs["fastMode"] = rng.choice((True, False))
                    if rng.random() < 0.4:
                        prefs["ultrafast"] = True
                    if rng.random() < 0.4:
                        prefs["backupModels"] = {"automatic": True, "order": ["m2", "m1"]}
                    if rng.random() < 0.3:
                        prefs["hidden"] = True
                    if rng.random() < 0.4:
                        prefs["notificationLevel"] = rng.choice(("all", "mentions"))
                    if idx == 0 and rng.random() < 0.7:
                        prefs["pinned"] = True
                    if a_api_keys:
                        prefs["apiKeyNames"] = a_api_keys

                    agent_meta: dict[str, Any] = {
                        "name": f"에이전트 {a_key} {step}",
                        "title": f"Title {a_key}",
                        "description": f"Desc {a_key}",
                        "avatarSeed": f"seed-{a_key}",
                        "avatarHue": 100 + idx,
                        "avatar": None,
                        "provider": "pi",
                        "model": "local/gpt-test",
                        "reasoningEffort": rng.choice(("medium", "high", "xhigh")),
                        "notifications": rng.choice((True, False)),
                        "skills": a_skills,
                        "mcpServers": a_mcps,
                        "files": None,
                        "routines": routines,
                        "preferences": prefs,
                    }

                    a_dir = agents_root / a_key
                    a_dir.mkdir(parents=True, exist_ok=True)
                    _write_varied_json(
                        a_dir / AGENT_METADATA_FILENAME,
                        _shuffle_dict_keys(agent_meta, rng),
                        rng,
                    )
                    if rng.random() < 0.5:
                        (a_dir / AGENT_INSTRUCTIONS_FILENAME).write_text(
                            f"# Rules for {a_key} step {step}\n",
                            encoding="utf-8",
                        )

                active_channels = rng.sample(all_channel_keys, rng.randint(1, len(all_channel_keys)))
                channels_out: list[dict[str, Any]] = []
                for ck in active_channels:
                    c_members = rng.sample(active_agents, rng.randint(1, len(active_agents)))
                    c_rkeys = [f"{ck}-r2", f"{ck}-r1"] if rng.random() < 0.5 else []
                    rng.shuffle(c_rkeys)
                    c_routines = [
                        {
                            "key": rk,
                            "name": rk,
                            "instruction": "Channel routine",
                            **({"active": True} if rng.choice((True, False)) else {}),
                            "timezone": "UTC",
                            "schedule": {"kind": "daily", "time": "10:00"},
                            "limitPolicy": "wait",
                            "missedPolicy": "skip",
                        }
                        for rk in c_rkeys
                    ]
                    ch_obj: dict[str, Any] = {
                        "key": ck,
                        "name": f"room-{ck}",
                        "title": f"Room {ck}",
                        "instructions": f"Channel {ck} step {step}",
                        "members": c_members,
                        "lead": rng.choice((c_members[0], None)),
                        "isolated": rng.choice((True, False)),
                        "image": None,
                        "archived": rng.choice((True, False)),
                        "routines": c_routines,
                    }
                    if rng.random() < 0.7:
                        ch_obj["retryRule"] = rng.choice(("wait", "backup", "lead"))
                    if rng.random() < 0.7:
                        ch_obj["parallelLimit"] = rng.randint(1, 8)
                    if rng.random() < 0.7:
                        ch_obj["assignmentLimit"] = rng.randint(1, 64)
                    if rng.random() < 0.5:
                        ch_obj["pinned"] = rng.choice((True, False))
                    channels_out.append(ch_obj)

                active_wfs = rng.sample(all_wf_titles, rng.randint(0, len(all_wf_titles)))
                workflows_out: list[dict[str, Any]] = []
                for wt in active_wfs:
                    node_agent = rng.choice(active_agents)
                    workflows_out.append(
                        {
                            "title": wt,
                            "format": 1,
                            "graph": {
                                "nodes": [
                                    {
                                        "id": "n-two",
                                        "kind": "agent",
                                        "at": {"x": 200, "y": 50},
                                        "size": {"font": 12, "height": 80, "width": 160},
                                        "locked": rng.choice((True, False)),
                                        "fields": {"agentId": node_agent},
                                    },
                                    {
                                        "id": "n-one",
                                        "kind": "trigger",
                                        "at": {"x": 10, "y": 10},
                                        "fields": {"kind": "manual"},
                                    },
                                ],
                                "edges": [
                                    {"id": "e-1", "from": "n-one", "to": "n-two", "type": "text"},
                                ],
                                "strokes": [],
                            },
                        }
                    )

                sec_agents = list(active_agents)
                rng.shuffle(sec_agents)
                sec_channels = list(active_channels)
                rng.shuffle(sec_channels)
                split_a = len(sec_agents) // 2
                sidebar_sections = [
                    {
                        "name": "Child Group",
                        "parent": "Root Group",
                        "agentKeys": sec_agents[:split_a],
                        "channelKeys": sec_channels,
                    },
                    {
                        "name": "Root Group",
                        "agentKeys": sec_agents[split_a:],
                        "channelKeys": [],
                    },
                ]
                rng.shuffle(sidebar_sections)

                flows: list[dict[str, Any]] = []
                if len(active_agents) >= 2 and all_recurring_keys:
                    for rk in rng.sample(all_recurring_keys, rng.randint(0, min(2, len(all_recurring_keys)))):
                        from_a, to_a = rng.sample(active_agents, 2)
                        flows.append(
                            {
                                "routineKey": rk,
                                "fromAgentKey": from_a,
                                "toAgentKey": to_a,
                                "instruction": f"flow {step}",
                            }
                        )
                    rng.shuffle(flows)

                positions: list[dict[str, Any]] = []
                for a_key, r_keys in routine_keys_by_agent.items():
                    if r_keys and rng.random() < 0.5:
                        positions.append(
                            {
                                "agentKey": a_key,
                                "nodeKey": f"routine:{r_keys[0]}",
                                "x": 15.0 + step,
                                "y": 25.0,
                            }
                        )
                rng.shuffle(positions)

                settings_obj: dict[str, Any] = {
                    "customProviders": [
                        {
                            "id": "z-prov",
                            "name": "Z Prov",
                            "baseUrl": "http://z.example/v1",
                            "apiKey": f"sk-z-{step}",
                            "models": [{"id": "m-z", "name": "m-z"}],
                            "headers": [],
                            "harness": "pi",
                        },
                        {
                            "id": "a-prov",
                            "name": "A Prov",
                            "baseUrl": "http://a.example/v1",
                            "apiKey": None,
                            "models": [{"id": "m-a", "name": "m-a"}],
                            "headers": [],
                        },
                    ],
                    "customAgents": [
                        {
                            "id": "z-cli",
                            "name": "Z CLI",
                            "command": "z-cli",
                            "args": ["--flag"],
                            "envNames": ["Z_ENV", "A_ENV"],
                            "env": {"Z_ENV": f"zv-{step}", "A_ENV": "av"},
                        }
                    ],
                    "sidebarSections": sidebar_sections,
                    "routineFlows": flows,
                    "cleared": [],
                }
                if positions:
                    settings_obj["routineFlowPositions"] = positions

                server_obj = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
                compaction_entries = [
                    {
                        "provider": provider,
                        "tokens": rng.choice((None, 100_000, 200_000, 600_000, 1_000_000)),
                    }
                    for provider in rng.sample(
                        CONTEXT_COMPACTION_SIZE_PROVIDERS,
                        rng.randint(0, len(CONTEXT_COMPACTION_SIZE_PROVIDERS)),
                    )
                ]
                rng.shuffle(compaction_entries)
                server_obj["contextCompactionSizes"] = compaction_entries
                server_obj["modelVisibility"] = [
                    {"provider": "z-prov", "hidden": ["m2", "m1"]},
                    {"provider": "a-prov", "hidden": ["b", "a"]},
                ]

                vault_obj = {
                    "logins": [
                        {"id": "login-2", "website": "https://two.example", "username": f"u2-{step}"},
                        {"id": "login-1", "website": "https://one.example", "username": f"u1-{step}"},
                    ],
                    "cards": [],
                    "contact_info": [],
                    "api_keys": {k: f"secret-{k}-{step}" for k in active_api_keys},
                }

                _write_varied_json(cfg_dir / "channels.json", _shuffle_dict_keys(channels_out, rng), rng)
                _write_varied_json(cfg_dir / "mcp.json", _shuffle_dict_keys(mcp_entries, rng), rng)
                _write_varied_json(cfg_dir / "server.json", _shuffle_dict_keys(server_obj, rng), rng)
                _write_varied_json(cfg_dir / "settings.json", _shuffle_dict_keys(settings_obj, rng), rng)
                _write_varied_json(cfg_dir / "vault.json", _shuffle_dict_keys(vault_obj, rng), rng)
                _write_varied_json(cfg_dir / "workflows.json", _shuffle_dict_keys(workflows_out, rng), rng)

                fp_before = load_desired_state(cfg_dir).fingerprint
                format_openbot(config_dir=cfg_dir)
                self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before, f"step={step}")
                self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed, f"step={step}")
                self.assertFalse(format_openbot(config_dir=cfg_dir).changed, f"step={step}")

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

                exp = export_openbot(
                    output_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                )
                self.assertFalse(exp.changed, f"step={step}: export reported changes after fmt+apply")

    def test_fmt_canonicalizes_context_compaction_sizes_and_migrates_legacy_claude_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            _write_minimal_config(cfg_dir)
            server_path = cfg_dir / "server.json"

            unsorted_with_defaults = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
            unsorted_with_defaults["contextCompactionSizes"] = [
                {"provider": "pi", "tokens": 600_000},
                {"provider": "opencode", "tokens": DEFAULT_CONTEXT_COMPACTION_SIZE},
                {"provider": "claude", "tokens": None},
                {"provider": "codex", "tokens": 300_000},
            ]
            server_path.write_text(
                json.dumps(dict(reversed(list(unsorted_with_defaults.items()))), separators=(",", ":")),
                encoding="utf-8",
            )
            fp_before = load_desired_state(cfg_dir).fingerprint
            fmt_res = format_openbot(config_dir=cfg_dir)
            self.assertEqual(fmt_res.changed_files, ("server.json",))
            self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before)
            self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)

            formatted_server = json.loads(server_path.read_text(encoding="utf-8"))
            self.assertEqual(
                formatted_server["contextCompactionSizes"],
                [
                    {"provider": "claude", "tokens": None},
                    {"provider": "codex", "tokens": 300_000},
                    {"provider": "pi", "tokens": 600_000},
                ],
            )

            for legacy_val, extra_sizes, expected_list in (
                (None, None, [{"provider": "claude", "tokens": None}]),
                (DEFAULT_CONTEXT_COMPACTION_SIZE, None, []),
                (
                    400_000,
                    [
                        {"provider": "pi", "tokens": 800_000},
                        {"provider": "codex", "tokens": DEFAULT_CONTEXT_COMPACTION_SIZE},
                        {"provider": "antigravity", "tokens": None},
                    ],
                    [
                        {"provider": "antigravity", "tokens": None},
                        {"provider": "claude", "tokens": 400_000},
                        {"provider": "pi", "tokens": 800_000},
                    ],
                ),
            ):
                legacy_server = {
                    k: v for k, v in DEFAULT_SERVER_PREFERENCES.items() if k != "contextCompactionSizes"
                }
                legacy_server["claudeCompactWindow"] = legacy_val
                if extra_sizes is not None:
                    legacy_server["contextCompactionSizes"] = extra_sizes
                server_path.write_text(json.dumps(legacy_server, indent=2) + "\n", encoding="utf-8")
                legacy_fp = load_desired_state(cfg_dir).fingerprint
                self.assertEqual(format_openbot(config_dir=cfg_dir).changed_files, ("server.json",))
                self.assertEqual(load_desired_state(cfg_dir).fingerprint, legacy_fp)
                self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)
                migrated = json.loads(server_path.read_text(encoding="utf-8"))
                self.assertNotIn("claudeCompactWindow", migrated)
                self.assertEqual(migrated["contextCompactionSizes"], expected_list)

    def test_context_compaction_sizes_property_convergence(self) -> None:
        rng = random.Random(20261208)
        password = "prop-compaction-pw"
        preset_choices = (None, 100_000, 150_000, 200_000, 300_000, 400_000, 600_000, 800_000, 1_000_000)

        def _pick_tokens() -> int | None:
            if rng.random() < 0.7:
                return rng.choice(preset_choices)
            return rng.randint(CONTEXT_COMPACTION_SIZE_MIN_TOKENS, CONTEXT_COMPACTION_SIZE_MAX_TOKENS)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "cfg"
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            create_empty_v73_db(data_dir / OPENBOT_DB_FILENAME)
            SafeStorageResolver(password, data_dir=data_dir).encrypt_base64("{}", "seed")
            _write_minimal_config(cfg_dir)
            write_bindings(cfg_dir, data_dir, ())

            for step in range(25):
                use_legacy = rng.random() < 0.35
                chosen_providers = rng.sample(
                    CONTEXT_COMPACTION_SIZE_PROVIDERS,
                    rng.randint(0, len(CONTEXT_COMPACTION_SIZE_PROVIDERS)),
                )
                if use_legacy:
                    chosen_providers = [p for p in chosen_providers if p != "claude"]
                sizes_list = [{"provider": provider, "tokens": _pick_tokens()} for provider in chosen_providers]
                rng.shuffle(sizes_list)

                server_obj = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
                if use_legacy:
                    if rng.random() < 0.7:
                        server_obj["contextCompactionSizes"] = sizes_list
                    else:
                        server_obj.pop("contextCompactionSizes")
                    server_obj["claudeCompactWindow"] = _pick_tokens()
                else:
                    server_obj["contextCompactionSizes"] = sizes_list

                _write_varied_json(cfg_dir / "server.json", _shuffle_dict_keys(server_obj, rng), rng)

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

                desired_list = load_desired_state(cfg_dir).server["contextCompactionSizes"]
                self.assertEqual(
                    [item["provider"] for item in desired_list],
                    sorted(item["provider"] for item in desired_list),
                )
                for item in desired_list:
                    self.assertNotEqual(item["tokens"], DEFAULT_CONTEXT_COMPACTION_SIZE)
                desired_map = {item["provider"]: item["tokens"] for item in desired_list}

                claude_file = data_dir / SERVER_PREFERENCE_FILES["claudeCompactWindow"]
                sizes_file = data_dir / SERVER_PREFERENCE_FILES["contextCompactionSizes"]
                if claude_file.exists():
                    claude_disk = json.loads(claude_file.read_text(encoding="utf-8"))
                    self.assertEqual(claude_disk["version"], 1)
                    self.assertIsNot(type(claude_disk["version"]), bool)
                    self.assertIn("tokens", claude_disk)
                    self.assertEqual(
                        claude_disk["tokens"],
                        desired_map.get("claude", DEFAULT_CONTEXT_COMPACTION_SIZE),
                    )
                else:
                    self.assertNotIn("claude", desired_map)

                if sizes_file.exists():
                    sizes_disk = json.loads(sizes_file.read_text(encoding="utf-8"))
                    self.assertEqual(sizes_disk["version"], 1)
                    self.assertIsNot(type(sizes_disk["version"]), bool)
                    self.assertIsInstance(sizes_disk["sizes"], dict)
                    self.assertNotIn("claude", sizes_disk["sizes"])
                    for provider, tokens in sizes_disk["sizes"].items():
                        self.assertIn(provider, CONTEXT_COMPACTION_SIZE_PROVIDERS)
                        self.assertNotEqual(tokens, DEFAULT_CONTEXT_COMPACTION_SIZE)
                        self.assertTrue(
                            tokens is None
                            or (
                                isinstance(tokens, int)
                                and not isinstance(tokens, bool)
                                and CONTEXT_COMPACTION_SIZE_MIN_TOKENS <= tokens <= CONTEXT_COMPACTION_SIZE_MAX_TOKENS
                            )
                        )
                    self.assertEqual(
                        sizes_disk["sizes"],
                        {
                            provider: tokens
                            for provider, tokens in desired_map.items()
                            if provider != "claude"
                        },
                    )
                else:
                    self.assertEqual(
                        [p for p in desired_map if p != "claude"],
                        [],
                    )

                post_plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post_plan.operations, (), f"step={step}: {post_plan.operations}")

                exp = export_openbot(
                    output_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                )
                self.assertFalse(exp.changed, f"step={step}: export changed after fmt+apply")

            self.assertTrue((data_dir / SERVER_PREFERENCE_FILES["claudeCompactWindow"]).is_file())
            self.assertTrue((data_dir / SERVER_PREFERENCE_FILES["contextCompactionSizes"]).is_file())

    def test_fmt_channel_retry_rule_and_parallel_limit_key_order_and_default_omission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            _write_minimal_config(cfg_dir)
            agent_a_dir = cfg_dir / AGENTS_DIRNAME / "agent-a"
            agent_a_dir.mkdir(parents=True)
            (agent_a_dir / AGENT_METADATA_FILENAME).write_text(
                json.dumps(
                    {
                        "name": "Agent A",
                        "title": "",
                        "description": "",
                        "avatarSeed": "seed-a",
                        "avatarHue": 30,
                        "avatar": None,
                        "provider": "pi",
                        "model": "local/gpt-test",
                        "reasoningEffort": "high",
                        "notifications": True,
                        "skills": [],
                        "mcpServers": [],
                        "files": None,
                        "routines": [],
                        "preferences": {"autoApprove": True},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg_dir / "channels.json").write_text(
                json.dumps(
                    [
                        {
                            "routines": [],
                            "archived": False,
                            "image": None,
                            "assignmentLimit": 8,
                            "parallelLimit": 2,
                            "retryRule": "wait",
                            "isolated": True,
                            "lead": "agent-a",
                            "members": ["agent-a"],
                            "instructions": "",
                            "title": "",
                            "name": "defaults-room",
                            "key": "ch-defaults",
                        },
                        {
                            "routines": [],
                            "archived": False,
                            "image": None,
                            "assignmentLimit": 16,
                            "parallelLimit": 5,
                            "retryRule": "backup",
                            "icon": {"name": "code", "hue": 55},
                            "isolated": False,
                            "lead": "agent-a",
                            "members": ["agent-a"],
                            "instructions": "",
                            "title": "",
                            "name": "custom-room",
                            "key": "ch-custom",
                        },
                    ],
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            fp_before = load_desired_state(cfg_dir).fingerprint
            res = format_openbot(config_dir=cfg_dir)
            self.assertIn("channels.json", res.changed_files)
            self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before)

            channels = json.loads((cfg_dir / "channels.json").read_text(encoding="utf-8"))
            self.assertEqual([c["key"] for c in channels], ["ch-custom", "ch-defaults"])
            self.assertEqual(
                list(channels[0].keys()),
                [
                    "key",
                    "name",
                    "title",
                    "instructions",
                    "members",
                    "lead",
                    "isolated",
                    "icon",
                    "retryRule",
                    "parallelLimit",
                    "assignmentLimit",
                    "image",
                    "archived",
                    "routines",
                ],
            )
            self.assertEqual(channels[0]["retryRule"], "backup")
            self.assertEqual(channels[0]["parallelLimit"], 5)
            self.assertEqual(channels[0]["assignmentLimit"], 16)
            self.assertNotIn("retryRule", channels[1])
            self.assertNotIn("parallelLimit", channels[1])
            self.assertNotIn("assignmentLimit", channels[1])
            self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)

    def test_fmt_canonicalizes_agent_memory_source_key_order_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            _write_minimal_config(cfg_dir)
            agents_specs = {
                "agent-local": {
                    "memory": True,
                    "memorySource": {
                        "bankId": "shared-bank",
                        "apiKey": "hs-secret",
                        "url": "http://localhost:8888/mcp",
                        "app": "hindsight",
                    },
                    "autoApprove": True,
                },
                "agent-cloud-default": {
                    "memorySource": {
                        "url": "https://api.hindsight.ai/mcp",
                        "app": "hindsight",
                    },
                    "autoApprove": True,
                },
                "agent-cloud-key": {
                    "memorySource": {
                        "apiKey": "hs-cloud-key",
                        "app": "hindsight",
                    },
                    "autoApprove": True,
                },
                "agent-mem0": {
                    "memorySource": {
                        "url": "https://mcp.mem0.ai/mcp/",
                        "app": "mem0",
                    },
                    "autoApprove": True,
                },
            }
            for key, prefs in agents_specs.items():
                agent_dir = cfg_dir / AGENTS_DIRNAME / key
                agent_dir.mkdir(parents=True, exist_ok=True)
                (agent_dir / AGENT_METADATA_FILENAME).write_text(
                    json.dumps(
                        {
                            "name": key,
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
            res = format_openbot(config_dir=cfg_dir)
            self.assertTrue(res.changed)
            self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before)

            local_meta = json.loads(
                (cfg_dir / AGENTS_DIRNAME / "agent-local" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8")
            )
            self.assertNotIn("memory", local_meta["preferences"])
            self.assertEqual(
                list(local_meta["preferences"]["memorySource"].keys()),
                ["app", "url", "apiKey", "bankId"],
            )
            self.assertEqual(
                local_meta["preferences"]["memorySource"],
                {
                    "app": "hindsight",
                    "url": "http://localhost:8888/mcp",
                    "apiKey": "hs-secret",
                    "bankId": "shared-bank",
                },
            )

            cloud_meta = json.loads(
                (cfg_dir / AGENTS_DIRNAME / "agent-cloud-default" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8")
            )
            self.assertEqual(cloud_meta["preferences"]["memorySource"], {"app": "hindsight"})

            cloud_key_meta = json.loads(
                (cfg_dir / AGENTS_DIRNAME / "agent-cloud-key" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8")
            )
            self.assertEqual(
                cloud_key_meta["preferences"]["memorySource"],
                {
                    "app": "hindsight",
                    "url": "https://api.hindsight.ai/mcp",
                    "apiKey": "hs-cloud-key",
                },
            )

            mem0_meta = json.loads(
                (cfg_dir / AGENTS_DIRNAME / "agent-mem0" / AGENT_METADATA_FILENAME).read_text(encoding="utf-8")
            )
            self.assertEqual(mem0_meta["preferences"]["memorySource"], {"app": "mem0"})
            self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)

    def test_fmt_canonicalizes_server_skill_limit_key_order_default_and_rejects_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            _write_minimal_config(cfg_dir)
            server_path = cfg_dir / "server.json"

            legacy_server = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
            legacy_server.pop("skillLimit")
            server_path.write_text(json.dumps(legacy_server, indent=2) + "\n", encoding="utf-8")
            fp_before = load_desired_state(cfg_dir).fingerprint
            res = format_openbot(config_dir=cfg_dir)
            self.assertEqual(res.changed_files, ("server.json",))
            self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before)

            formatted = json.loads(server_path.read_text(encoding="utf-8"))
            self.assertEqual(list(formatted.keys()), list(DEFAULT_SERVER_PREFERENCES.keys()))
            self.assertEqual(formatted["skillLimit"], {"limit": DEFAULT_AGENT_SKILL_LIMIT})
            self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)

            rng = random.Random(128)
            for valid_limit in AGENT_SKILL_LIMITS:
                custom = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
                custom["skillLimit"] = {"limit": valid_limit}
                _write_varied_json(server_path, _shuffle_dict_keys(custom, rng), rng)
                fp_valid = load_desired_state(cfg_dir).fingerprint
                format_openbot(config_dir=cfg_dir)
                self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_valid)
                parsed = json.loads(server_path.read_text(encoding="utf-8"))
                self.assertEqual(list(parsed.keys()), list(DEFAULT_SERVER_PREFERENCES.keys()))
                self.assertEqual(parsed["skillLimit"], {"limit": valid_limit})
                self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)

            for bad_value in (128, None, {}, {"limit": 512}, {"limit": True}, {"limit": 128, "extra": 1}):
                bad_server = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
                bad_server["skillLimit"] = bad_value
                raw_text = json.dumps(bad_server, separators=(",", ":"))
                server_path.write_text(raw_text, encoding="utf-8")
                with self.assertRaises(PlanError, msg=f"accepted {bad_value!r}"):
                    format_openbot(config_dir=cfg_dir)
                self.assertEqual(server_path.read_text(encoding="utf-8"), raw_text)

    def test_fmt_canonicalizes_webhook_routines_and_rejects_invalid_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            _write_minimal_config(cfg_dir)
            agent_dir = cfg_dir / AGENTS_DIRNAME / "agent-a"
            agent_dir.mkdir(parents=True, exist_ok=True)
            meta_path = agent_dir / AGENT_METADATA_FILENAME
            channels_path = cfg_dir / "channels.json"

            meta = {
                "name": "Agent A",
                "title": "",
                "description": "",
                "avatarSeed": "agent-a",
                "avatarHue": None,
                "avatar": None,
                "provider": "pi",
                "model": "local/m",
                "reasoningEffort": "high",
                "notifications": True,
                "skills": [],
                "mcpServers": [],
                "files": None,
                "routines": [
                    {
                        "runIn": "thread",
                        "webhook": {
                            "filters": [
                                {"value": "opened", "pointer": "/action"},
                                {"value": 42, "pointer": "/number"},
                                {"value": True, "pointer": "/draft"},
                                {"value": None, "pointer": "/milestone"},
                            ],
                            "eventType": "pull_request",
                        },
                        "timezone": "UTC",
                        "instruction": "Review PR",
                        "name": "PR Opened",
                        "key": "pr-hook",
                    },
                    {
                        "webhook": {},
                        "timezone": "UTC",
                        "instruction": "Any event",
                        "name": "Catch All",
                        "key": "any-hook",
                    },
                ],
                "preferences": {"autoApprove": True},
            }
            meta_path.write_text(json.dumps(meta, separators=(",", ":")), encoding="utf-8")

            channels = [
                {
                    "key": "ch-1",
                    "name": "general",
                    "title": "",
                    "instructions": "",
                    "members": ["agent-a"],
                    "lead": "agent-a",
                    "image": None,
                    "archived": False,
                    "routines": [
                        {
                            "webhook": {"eventType": "deploy"},
                            "timezone": "UTC",
                            "instruction": "Announce deploy",
                            "name": "Deploy Hook",
                            "key": "ch-deploy-hook",
                        }
                    ],
                }
            ]
            channels_path.write_text(json.dumps(channels, separators=(",", ":")), encoding="utf-8")

            fp_before = load_desired_state(cfg_dir).fingerprint
            res = format_openbot(config_dir=cfg_dir)
            self.assertTrue(res.changed)
            self.assertEqual(load_desired_state(cfg_dir).fingerprint, fp_before)
            self.assertFalse(format_openbot(config_dir=cfg_dir, check=True).changed)

            formatted_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual([r["key"] for r in formatted_meta["routines"]], ["any-hook", "pr-hook"])
            self.assertEqual(
                list(formatted_meta["routines"][0].keys()),
                ["key", "name", "instruction", "active", "timezone", "webhook", "limitPolicy", "missedPolicy", "runIn"],
            )
            self.assertEqual(
                formatted_meta["routines"][0]["webhook"],
                {"eventType": None, "filters": []},
            )
            self.assertEqual(
                list(formatted_meta["routines"][1]["webhook"].keys()),
                ["eventType", "filters"],
            )
            self.assertEqual(
                list(formatted_meta["routines"][1]["webhook"]["filters"][0].keys()),
                ["pointer", "value"],
            )

            formatted_channels = json.loads(channels_path.read_text(encoding="utf-8"))
            self.assertEqual(
                list(formatted_channels[0]["routines"][0].keys()),
                ["key", "name", "instruction", "active", "timezone", "webhook", "limitPolicy", "missedPolicy"],
            )
            self.assertEqual(
                formatted_channels[0]["routines"][0]["webhook"],
                {"eventType": "deploy", "filters": []},
            )

            invalid_routines: list[tuple[dict[str, Any], str]] = [
                (
                    {
                        "key": "bad-both",
                        "name": "Both",
                        "instruction": "x",
                        "active": True,
                        "timezone": "UTC",
                        "schedule": {"kind": "daily", "time": "09:00"},
                        "webhook": {"eventType": "deploy", "filters": []},
                    },
                    "cannot set both 'schedule' and 'webhook'",
                ),
                (
                    {
                        "key": "bad-neither",
                        "name": "Neither",
                        "instruction": "x",
                        "active": True,
                        "timezone": "UTC",
                    },
                    "expected either 'schedule' or 'webhook'",
                ),
                (
                    {
                        "key": "bad-extra-key",
                        "name": "Extra",
                        "instruction": "x",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {"eventType": "deploy", "url": "https://example.com"},
                    },
                    "unexpected key 'url'",
                ),
                (
                    {
                        "key": "bad-secret-key",
                        "name": "Secret",
                        "instruction": "x",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {"secret": "whsec_leak"},
                    },
                    "unexpected key 'secret'",
                ),
                (
                    {
                        "key": "bad-event-type",
                        "name": "Empty Event",
                        "instruction": "x",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {"eventType": "   ", "filters": []},
                    },
                    "eventType",
                ),
                (
                    {
                        "key": "bad-pointer",
                        "name": "Bad Pointer",
                        "instruction": "x",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {"eventType": None, "filters": [{"pointer": "no-slash", "value": "x"}]},
                    },
                    "JSON Pointer",
                ),
                (
                    {
                        "key": "bad-tilde",
                        "name": "Bad Tilde",
                        "instruction": "x",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {"eventType": None, "filters": [{"pointer": "/a~2b", "value": "x"}]},
                    },
                    "JSON Pointer",
                ),
                (
                    {
                        "key": "bad-value",
                        "name": "Bad Value",
                        "instruction": "x",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {"eventType": None, "filters": [{"pointer": "/a", "value": ["not-scalar"]}]},
                    },
                    "JSON scalar",
                ),
                (
                    {
                        "key": "bad-inactive",
                        "name": "Inactive Webhook",
                        "instruction": "x",
                        "active": False,
                        "timezone": "UTC",
                        "webhook": {"eventType": None, "filters": []},
                    },
                    "inactive routines",
                ),
            ]
            for bad_routine, expected_msg in invalid_routines:
                bad_meta = copy.deepcopy(formatted_meta)
                bad_meta["routines"] = [bad_routine]
                raw = json.dumps(bad_meta, indent=2) + "\n"
                meta_path.write_text(raw, encoding="utf-8")
                with self.assertRaises(PlanError, msg=f"accepted {bad_routine!r}") as ctx:
                    format_openbot(config_dir=cfg_dir)
                self.assertIn(expected_msg, "\n".join(ctx.exception.errors))
                self.assertEqual(meta_path.read_text(encoding="utf-8"), raw)

            too_many_meta = copy.deepcopy(formatted_meta)
            too_many_meta["routines"] = [
                {
                    "key": f"wh-{idx}",
                    "name": f"Hook {idx}",
                    "instruction": "x",
                    "active": True,
                    "timezone": "UTC",
                    "webhook": {"eventType": None, "filters": []},
                }
                for idx in range(64)
            ]
            meta_path.write_text(json.dumps(too_many_meta, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PlanError) as limit_ctx:
                format_openbot(config_dir=cfg_dir)
            self.assertIn("exceeds maximum of 64 webhook routes", "\n".join(limit_ctx.exception.errors))
