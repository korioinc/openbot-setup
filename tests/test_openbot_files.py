from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openbot_setup.constants import (
    AGENT_API_KEYS_DIRNAME,
    AGENT_NOTIFICATION_LEVELS_FILENAME,
    AGENT_SKILL_LIMITS,
    CUSTOM_AGENTS_FILENAME,
    CUSTOM_PROVIDERS_FILENAME,
    DEFAULT_AGENT_SKILL_LIMIT,
    DEFAULT_CONTEXT_COMPACTION_SIZE,
    DEFAULT_SERVER_PREFERENCES,
    MCP_ACCESS_FILENAME,
    SERVER_PREFERENCE_FILES,
    SIDEBAR_LAYOUT_FILENAME,
    SIDEBAR_PIN_LIMIT,
    SIDEBAR_PINS_FILENAME,
    VAULT_FILENAME,
    WRITTEN_KEYS_FILENAME,
)
from openbot_setup.errors import ExportError, VaultError
from openbot_setup.openbot_files import (
    SidebarLayoutSnapshot,
    SidebarPinsSnapshot,
    read_approval_automation,
    read_custom_agents,
    read_custom_providers,
    read_files_snapshot,
    read_mcp_access,
    read_plain_agent_api_keys,
    read_server_preferences,
    read_sidebar_layout,
    read_sidebar_pins,
    read_vault_record,
    resolve_sidebar_folder_parents,
    sidebar_folder_tree_order,
    validate_sidebar_layout_payload,
)
from openbot_setup.safe_storage import SafeStorageResolver


class OpenBotFilesTests(unittest.TestCase):
    def test_default_server_preferences_when_files_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs = read_server_preferences(Path(tmp))
            self.assertEqual(prefs, DEFAULT_SERVER_PREFERENCES)

    def test_server_preferences_overrides_and_model_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "openbot-server-personality-v1.json").write_text(
                json.dumps({"version": 1, "responseStyle": "classic"}),
                encoding="utf-8",
            )
            (data_dir / "openbot-model-visibility-v1.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "pi": {"hidden": ["m2", "m1"]},
                            "anthropic": {"hidden": ["c2", "c1", "c2"]},
                            "empty": {"hidden": []},
                        },
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "openbot-machine-alerts-v1.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "diskPercent": 85,
                        "memoryPercent": 80,
                        "cpuPercent": 90,
                        "responsibleMemberId": "member-123",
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
                                "server": "mentions",
                                "agents": {"agent-1": "all"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            prefs = read_server_preferences(data_dir)
            self.assertEqual(prefs["personality"], {"responseStyle": "classic"})
            self.assertEqual(
                prefs["modelVisibility"],
                [
                    {"provider": "anthropic", "hidden": ["c1", "c2"]},
                    {"provider": "pi", "hidden": ["m1", "m2"]},
                ],
            )
            self.assertEqual(
                prefs["machineAlerts"],
                {
                    "diskPercent": 85,
                    "memoryPercent": 80,
                    "cpuPercent": 90,
                    "responsibleMemberId": None,
                },
            )
            self.assertEqual(prefs["ownerNotificationLevel"], "mentions")

    def test_approval_automation_versions_and_sidebar_pins_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertEqual(read_approval_automation(data_dir), (True, {}))

            (data_dir / "openbot-approval-automation-v1.json").write_text(
                json.dumps({"version": 1, "turbo": False, "autoApproveAgentIds": ["a1"]}),
                encoding="utf-8",
            )
            self.assertEqual(read_approval_automation(data_dir), (True, {"a1": False}))

            (data_dir / "openbot-approval-automation-v3.json").write_text(
                json.dumps(
                    {
                        "version": 3,
                        "defaultAutoApprove": False,
                        "autoApproveOverrides": {"a2": True},
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(read_approval_automation(data_dir), (False, {"a2": True}))

            (data_dir / SIDEBAR_PINS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "members": {
                            "owner": {
                                "items": [
                                    {"kind": "agent", "id": "a2"},
                                    {"kind": "channel", "id": "c1"},
                                ],
                                "updatedAt": "2026-12-05T00:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                read_sidebar_pins(data_dir),
                SidebarPinsSnapshot(
                    agent_ids=frozenset({"a2"}),
                    channel_ids=frozenset({"c1"}),
                ),
            )

            sec_id = "11111111-1111-4111-8111-111111111111"
            child_id = "22222222-2222-4222-8222-222222222222"
            (data_dir / SIDEBAR_LAYOUT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 2,
                        "revision": 1,
                        "sections": [
                            {"id": sec_id, "name": "Dev"},
                            {"id": child_id, "name": "Backend", "parentId": sec_id},
                        ],
                        "order": ["people", "unassigned", sec_id, child_id],
                        "agentAssignments": {"a2": sec_id, "ch1": child_id},
                        "agentOrder": ["a2", "ch1"],
                    }
                ),
                encoding="utf-8",
            )
            layout = read_sidebar_layout(data_dir)
            self.assertEqual(
                layout,
                SidebarLayoutSnapshot(
                    sections=(
                        {"id": sec_id, "name": "Dev"},
                        {"id": child_id, "name": "Backend", "parentId": sec_id},
                    ),
                    section_order=("people", "unassigned", sec_id, child_id),
                    assignments={"a2": sec_id, "ch1": child_id},
                    agent_order=("a2", "ch1"),
                    issues=(),
                ),
            )

            (data_dir / SIDEBAR_LAYOUT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 2,
                        "revision": 1,
                        "sections": [{"id": "sec-1", "name": "Dev"}],
                        "order": ["sec-1"],
                        "agentAssignments": {"a2": "sec-1"},
                        "agentOrder": ["a2"],
                    }
                ),
                encoding="utf-8",
            )
            legacy_layout = read_sidebar_layout(data_dir)
            self.assertEqual(legacy_layout.sections, ({"id": "sec-1", "name": "Dev"},))
            self.assertEqual(legacy_layout.section_order, ("sec-1",))
            self.assertEqual(legacy_layout.assignments, {"a2": "sec-1"})
            self.assertEqual(legacy_layout.agent_order, ("a2",))
            self.assertEqual(legacy_layout.issues, ("order", "section_ids"))

    def test_vault_and_custom_secrets_decryption_ignores_logins_cards_contacts(self) -> None:
        password = "vault-test-password"
        storage = SafeStorageResolver(password)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            vault_payload = {
                "logins": [{"id": "l1", "website": "example.com", "username": "u", "password": "p", "notes": ""}],
                "cards": [{"id": "c1", "label": "card", "number": "4242"}],
                "contacts": [{"id": "k1", "label": "home"}],
                "apiKeys": [
                    {"id": "1", "name": "SHARED_TOKEN", "key": "shared-val", "notes": ""},
                    {
                        "id": "2",
                        "name": "AGENT_ONLY_KEY",
                        "key": "agent-val",
                        "notes": "",
                        "agents": ["agent-1"],
                    },
                ],
            }
            (data_dir / VAULT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "record": storage.encrypt_base64(json.dumps(vault_payload), "test-seed"),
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
                                "models": [],
                                "harness": "pi",
                                "secret": storage.encrypt_base64(
                                    json.dumps(
                                        {
                                            "apiKey": "provider-secret-123",
                                            "headers": [{"key": "X-Auth", "value": "hdr-val"}],
                                        }
                                    ),
                                    "test-seed",
                                ),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / CUSTOM_AGENTS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "agents": [
                            {
                                "id": "ca-1",
                                "name": "Custom CLI",
                                "command": "custom-cli",
                                "args": [],
                                "envNames": ["CLI_TOKEN"],
                                "secret": storage.encrypt_base64(
                                    json.dumps({"values": {"CLI_TOKEN": "cli-secret-val"}}),
                                    "test-seed",
                                ),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            keys_dir = data_dir / AGENT_API_KEYS_DIRNAME / "agent-1"
            keys_dir.mkdir(parents=True)
            (keys_dir / WRITTEN_KEYS_FILENAME).write_text("AGENT_ONLY_KEY\n", encoding="utf-8")
            (keys_dir / "AGENT_ONLY_KEY").write_text("stale-mirror", encoding="utf-8")
            (keys_dir / "PLAIN_UNMIGRATED").write_text("plain-val\n", encoding="utf-8")

            snap = read_files_snapshot(data_dir, storage)
            self.assertEqual(len(snap.vault_api_keys), 2)
            self.assertEqual(len(snap.vault_logins), 1)
            self.assertEqual(len(snap.vault_cards), 1)
            self.assertEqual(len(snap.vault_contacts), 1)
            self.assertEqual(snap.custom_providers[0]["apiKey"], "provider-secret-123")
            self.assertEqual(
                snap.custom_providers[0]["headers"],
                [{"key": "X-Auth", "value": "hdr-val"}],
            )
            self.assertEqual(snap.custom_providers[0]["needsApiKey"], True)
            self.assertEqual(snap.custom_providers[0]["harness"], "pi")
            self.assertEqual(snap.custom_agents[0]["env"], {"CLI_TOKEN": "cli-secret-val"})
            self.assertEqual(snap.plain_agent_api_keys, {"agent-1": {"PLAIN_UNMIGRATED": "plain-val"}})

            wrong_storage = SafeStorageResolver("bad-password")
            with self.assertRaises(VaultError):
                read_vault_record(data_dir, wrong_storage)
            with self.assertRaises(VaultError):
                read_custom_providers(data_dir, wrong_storage)
            with self.assertRaises(VaultError):
                read_custom_agents(data_dir, wrong_storage)
            self.assertEqual(read_plain_agent_api_keys(data_dir), {"agent-1": {"PLAIN_UNMIGRATED": "plain-val"}})

    def test_read_mcp_access_missing_valid_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertEqual(read_mcp_access(data_dir), {})

            access_path = data_dir / MCP_ACCESS_FILENAME
            access_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "revision": 4,
                        "servers": {
                            "mcp-all": {"agents": None, "everyone": "use", "roles": {}},
                            "mcp-none": {"agents": [], "everyone": "none", "roles": {"r1": "manage"}},
                            "mcp-some": {
                                "agents": ["agent-1", "agent-2"],
                                "everyone": "manage",
                                "roles": {"r2": "use"},
                            },
                        },
                        "memberServersLimited": True,
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                read_mcp_access(data_dir),
                {
                    "mcp-all": None,
                    "mcp-none": frozenset(),
                    "mcp-some": frozenset({"agent-1", "agent-2"}),
                },
            )
            snap = read_files_snapshot(data_dir, SafeStorageResolver("pw"))
            self.assertEqual(snap.mcp_server_agents["mcp-some"], frozenset({"agent-1", "agent-2"}))

            invalid_payloads = [
                {"version": 2, "revision": 0, "servers": {}},
                {"version": True, "revision": 0, "servers": {}},
                {"version": 1, "revision": -1, "servers": {}},
                {"version": 1, "revision": True, "servers": {}},
                {"version": 1, "revision": 0, "servers": []},
                {"version": 1, "revision": 0, "servers": {"mcp-1": {"agents": None, "everyone": "use"}}},
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": None, "everyone": "use", "roles": {}, "extra": 1}},
                },
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": None, "everyone": "admin", "roles": {}}},
                },
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": None, "everyone": "use", "roles": {"r1": "bad"}}},
                },
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": "agent-1", "everyone": "use", "roles": {}}},
                },
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": [""], "everyone": "use", "roles": {}}},
                },
            ]
            for payload in invalid_payloads:
                access_path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ExportError):
                    read_mcp_access(data_dir)

    def test_sidebar_layout_validation_and_folder_tree_helpers(self) -> None:
        s1 = "11111111-1111-4111-8111-111111111111"
        s2 = "22222222-2222-4222-8222-222222222222"
        s3 = "33333333-3333-4333-8333-333333333333"
        s4 = "44444444-4444-4444-8444-444444444444"

        sections = [
            {"id": s1, "name": "L0"},
            {"id": s2, "name": "L1", "parentId": s1},
            {"id": s3, "name": "L2", "parentId": s2},
            {"id": s4, "name": "L3", "parentId": s3},
        ]
        clamped = resolve_sidebar_folder_parents(sections, ["people", "unassigned", s1, s2, s3, s4])
        self.assertEqual(clamped, {s2: s1, s3: s2, s4: s2})

        cyc_sections = [
            {"id": s1, "name": "A", "parentId": s2},
            {"id": s2, "name": "B", "parentId": s1},
            {"id": s3, "name": "C", "parentId": s3},
            {"id": s4, "name": "D", "parentId": "99999999-9999-4999-8999-999999999999"},
        ]
        resolved_cyc = resolve_sidebar_folder_parents(cyc_sections, ["people", "unassigned", s1, s2, s3, s4])
        self.assertEqual(resolved_cyc, {s1: s2})

        tree_order = sidebar_folder_tree_order(["people", s1, "unassigned", s3, s2], {s2: s1, s3: s2})
        self.assertEqual(tree_order, ["people", s1, s2, s3, "unassigned"])

        valid_payload = {
            "version": 2,
            "revision": 3,
            "sections": sections[:3],
            "order": ["people", "unassigned", s1, s2, s3],
            "agentAssignments": {"agent-1": s1, "ch-1": s3},
            "agentOrder": ["agent-1", "ch-1"],
        }
        self.assertEqual(validate_sidebar_layout_payload(valid_payload), ())

        non_tree_order = {**valid_payload, "order": ["people", "unassigned", s1, s3, s2]}
        self.assertEqual(validate_sidebar_layout_payload(non_tree_order), ("order",))

        too_deep_payload = {
            "version": 2,
            "revision": 1,
            "sections": sections,
            "order": ["people", "unassigned", s1, s2, s3, s4],
            "agentAssignments": {},
            "agentOrder": [],
        }
        self.assertEqual(validate_sidebar_layout_payload(too_deep_payload), ("parent_ids",))

        too_deep_non_tree = {
            **too_deep_payload,
            "order": ["people", "unassigned", s1, s2, s4, s3],
        }
        self.assertEqual(validate_sidebar_layout_payload(too_deep_non_tree), ("parent_ids",))

        bad_version = {**valid_payload, "version": 1}
        self.assertEqual(validate_sidebar_layout_payload(bad_version), ("version",))

    def test_sidebar_pins_validation_dedup_and_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            pins_path = data_dir / SIDEBAR_PINS_FILENAME
            empty = SidebarPinsSnapshot(agent_ids=frozenset(), channel_ids=frozenset())

            self.assertEqual(read_sidebar_pins(data_dir), empty)

            invalid_files: list[dict[str, object]] = [
                {"version": 2, "members": {"owner": {"items": [], "updatedAt": "2026-12-05T00:00:00Z"}}},
                {"version": True, "members": {"owner": {"items": [], "updatedAt": "2026-12-05T00:00:00Z"}}},
                {"version": 1, "members": []},
                {"version": 1, "members": {}},
                {"version": 1, "members": {"owner": {"items": "bad", "updatedAt": "2026-12-05T00:00:00Z"}}},
                {"version": 1, "members": {"owner": {"items": []}}},
                {"version": 1, "members": {"owner": {"items": [], "updatedAt": None}}},
            ]
            for payload in invalid_files:
                pins_path.write_text(json.dumps(payload), encoding="utf-8")
                self.assertEqual(read_sidebar_pins(data_dir), empty)

            pins_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "members": {
                            "owner": {
                                "items": [
                                    {"kind": "agent", "id": "a1"},
                                    {"kind": "channel", "id": "c1"},
                                    {"kind": "channel", "id": "c1"},
                                    {"kind": "channel", "id": "c2", "extra": 1},
                                    {"kind": "channel", "id": ""},
                                    {"kind": "channel", "id": "x" * 129},
                                    {"kind": "person", "id": "p1"},
                                    {"kind": "agent", "id": "a2"},
                                ],
                                "updatedAt": "2026-12-05T00:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                read_sidebar_pins(data_dir),
                SidebarPinsSnapshot(
                    agent_ids=frozenset({"a1", "a2"}),
                    channel_ids=frozenset({"c1"}),
                ),
            )

            items_over_limit = [
                {"kind": "agent", "id": f"a-{i}"} for i in range(600)
            ] + [
                {"kind": "channel", "id": f"c-{i}"} for i in range(500)
            ]
            pins_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "members": {
                            "owner": {
                                "items": items_over_limit,
                                "updatedAt": "2026-12-05T00:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            limited = read_sidebar_pins(data_dir)
            self.assertEqual(len(limited.agent_ids) + len(limited.channel_ids), SIDEBAR_PIN_LIMIT)
            self.assertEqual(len(limited.agent_ids), 600)
            self.assertEqual(len(limited.channel_ids), 400)

    def test_context_compaction_sizes_read_validation_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            claude_path = data_dir / SERVER_PREFERENCE_FILES["claudeCompactWindow"]
            sizes_path = data_dir / SERVER_PREFERENCE_FILES["contextCompactionSizes"]

            prefs_missing = read_server_preferences(data_dir)
            self.assertEqual(prefs_missing["contextCompactionSizes"], [])

            for claude_tokens in (None, 100_000, DEFAULT_CONTEXT_COMPACTION_SIZE, 600_000, 1_000_000):
                claude_path.write_text(
                    json.dumps({"version": 1, "tokens": claude_tokens}),
                    encoding="utf-8",
                )
                sizes_path.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "sizes": {
                                "pi": 600_000,
                                "opencode": 1_000_000,
                                "codex": 100_000,
                                "deepseek": DEFAULT_CONTEXT_COMPACTION_SIZE,
                                "antigravity": None,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                expected = [
                    {"provider": "antigravity", "tokens": None},
                    *(
                        [{"provider": "claude", "tokens": claude_tokens}]
                        if claude_tokens != DEFAULT_CONTEXT_COMPACTION_SIZE
                        else []
                    ),
                    {"provider": "codex", "tokens": 100_000},
                    {"provider": "opencode", "tokens": 1_000_000},
                    {"provider": "pi", "tokens": 600_000},
                ]
                prefs = read_server_preferences(data_dir)
                self.assertEqual(prefs["contextCompactionSizes"], expected)

            sizes_path.unlink()
            invalid_claude_payloads: list[dict[str, object]] = [
                {"version": 2, "tokens": None},
                {"version": True, "tokens": None},
                {"version": 1},
                {"version": 1, "tokens": True},
                {"version": 1, "tokens": False},
                {"version": 1, "tokens": 99_999},
                {"version": 1, "tokens": 1_000_001},
                {"version": 1, "tokens": "200000"},
                {"version": 1, "tokens": 200000.0},
            ]
            for payload in invalid_claude_payloads:
                claude_path.write_text(json.dumps(payload), encoding="utf-8")
                prefs = read_server_preferences(data_dir)
                self.assertEqual(
                    prefs["contextCompactionSizes"],
                    [],
                    msg=f"failed fallback for {payload!r}",
                )

            claude_path.write_text(json.dumps({"version": 1, "tokens": 400_000}), encoding="utf-8")
            for bad_sizes_file in (
                {"version": 2, "sizes": {"pi": 600_000}},
                {"version": True, "sizes": {"pi": 600_000}},
                {"version": 1, "sizes": []},
            ):
                sizes_path.write_text(json.dumps(bad_sizes_file), encoding="utf-8")
                prefs = read_server_preferences(data_dir)
                self.assertEqual(
                    prefs["contextCompactionSizes"],
                    [{"provider": "claude", "tokens": 400_000}],
                )

            sizes_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "sizes": {
                            "claude": None,
                            "unknown": 600_000,
                            "codex": 99_999,
                            "opencode": 1_000_001,
                            "deepseek": True,
                            "inception": "600k",
                            "openrouter": 200000.5,
                            "antigravity": None,
                            "pi": 600_000,
                        },
                    }
                ),
                encoding="utf-8",
            )
            filtered = read_server_preferences(data_dir)
            self.assertEqual(
                filtered["contextCompactionSizes"],
                [
                    {"provider": "antigravity", "tokens": None},
                    {"provider": "claude", "tokens": 400_000},
                    {"provider": "pi", "tokens": 600_000},
                ],
            )

    def test_agent_defaults_allow_new_chat_default_true_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            defaults_path = data_dir / SERVER_PREFERENCE_FILES["agentDefaults"]

            self.assertIs(DEFAULT_SERVER_PREFERENCES["agentDefaults"]["allowNewChat"], True)
            self.assertIs(read_server_preferences(data_dir)["agentDefaults"]["allowNewChat"], True)

            defaults_path.write_text(json.dumps({"version": 1}), encoding="utf-8")
            self.assertIs(read_server_preferences(data_dir)["agentDefaults"]["allowNewChat"], True)

            for explicit in (False, True):
                defaults_path.write_text(
                    json.dumps({"version": 1, "allowNewChat": explicit}),
                    encoding="utf-8",
                )
                self.assertIs(
                    read_server_preferences(data_dir)["agentDefaults"]["allowNewChat"],
                    explicit,
                )

            for bad_payload in (
                {"version": 1, "allowNewChat": "false"},
                {"version": 1, "allowNewChat": 0},
                {"version": 1, "allowNewChat": 1},
                {"version": 1, "allowNewChat": None},
                {"version": True, "allowNewChat": False},
                {"version": 2, "allowNewChat": False},
            ):
                defaults_path.write_text(json.dumps(bad_payload), encoding="utf-8")
                self.assertIs(
                    read_server_preferences(data_dir)["agentDefaults"]["allowNewChat"],
                    True,
                    msg=f"failed fallback for {bad_payload!r}",
                )

    def test_agent_skill_limit_read_validation_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            skill_limit_path = data_dir / SERVER_PREFERENCE_FILES["skillLimit"]

            self.assertEqual(
                DEFAULT_SERVER_PREFERENCES["skillLimit"],
                {"limit": DEFAULT_AGENT_SKILL_LIMIT},
            )
            self.assertEqual(
                read_server_preferences(data_dir)["skillLimit"],
                {"limit": DEFAULT_AGENT_SKILL_LIMIT},
            )

            for valid_limit in AGENT_SKILL_LIMITS:
                skill_limit_path.write_text(
                    json.dumps({"version": 1, "limit": valid_limit}),
                    encoding="utf-8",
                )
                self.assertEqual(
                    read_server_preferences(data_dir)["skillLimit"],
                    {"limit": valid_limit},
                )

            for bad_payload in (
                {"version": 2, "limit": 64},
                {"version": True, "limit": 64},
                {"version": 1},
                {"version": 1, "limit": True},
                {"version": 1, "limit": False},
                {"version": 1, "limit": None},
                {"version": 1, "limit": 0},
                {"version": 1, "limit": 16},
                {"version": 1, "limit": 512},
                {"version": 1, "limit": "64"},
                {"version": 1, "limit": 64.0},
            ):
                skill_limit_path.write_text(json.dumps(bad_payload), encoding="utf-8")
                self.assertEqual(
                    read_server_preferences(data_dir)["skillLimit"],
                    {"limit": DEFAULT_AGENT_SKILL_LIMIT},
                    msg=f"failed fallback for {bad_payload!r}",
                )

            skill_limit_path.write_text("[]", encoding="utf-8")
            with self.assertRaises(ExportError):
                read_server_preferences(data_dir)
