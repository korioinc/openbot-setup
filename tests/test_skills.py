from __future__ import annotations

import io
import json
import os
import random
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from openbot_setup.apply import apply_openbot
from openbot_setup.bindings import load_binding_state
from openbot_setup.constants import OPENBOT_DB_FILENAME, RUN_MARKER_FILENAME, SKILL_OWNERSHIP_MARKER
from openbot_setup.errors import ApplyError, ExportError, PlanError
from openbot_setup.export import export_openbot
from openbot_setup.planning import plan_openbot
from openbot_setup.skills import (
    classify_workspace_skills,
    export_shared_skill_updates,
    index_shared_skills,
    skill_tree_manifest,
    sync_agent_workspace_skills,
)
from test_export import _encrypt_host_secret, _seed_full_openbot_dir


def _write_skill(root: Path, slug: str, content: str) -> Path:
    skill_dir = root / slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
    return skill_dir


class SkillsLifecycleTests(unittest.TestCase):
    def test_index_shared_skills_skips_dot_cache_and_rejects_duplicates_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s1 = root / "skills" / "category-a" / "shared-tool"
            s1.mkdir(parents=True)
            (s1 / "SKILL.md").write_text("# shared-tool\n", encoding="utf-8")

            cached = root / "skills" / ".cache" / "AGENT_A" / "skills" / "shared-tool"
            cached.mkdir(parents=True)
            (cached / "SKILL.md").write_text("# cached duplicate ignored\n", encoding="utf-8")

            indexed = index_shared_skills(root)
            self.assertEqual(indexed, {"shared-tool": s1})

            s2 = root / "skills" / "category-b" / "Shared-Tool"
            s2.mkdir(parents=True)
            (s2 / "SKILL.md").write_text("# collision\n", encoding="utf-8")
            with self.assertRaises(ExportError):
                index_shared_skills(root)

            for p in (s2 / "SKILL.md", s2):
                p.unlink() if p.is_file() else p.rmdir()
            outside = root / "outside"
            outside.mkdir()
            (outside / "SKILL.md").write_text("# outside\n", encoding="utf-8")
            (root / "skills" / "category-a" / "linked-skill").symlink_to(outside)
            with self.assertRaises(ExportError):
                index_shared_skills(root)

    def test_managed_skill_add_update_remove_and_preserve_unmanaged_skills(self) -> None:
        password = "skills-lifecycle-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            for folder in (".agents/skills", ".claude/skills"):
                builtin_dir = ws_a / folder / "openbot-data"
                builtin_dir.mkdir(parents=True, exist_ok=True)
                (builtin_dir / SKILL_OWNERSHIP_MARKER).write_text('{"managed":true}\n', encoding="utf-8")
                (builtin_dir / "SKILL.md").write_text("# builtin\n", encoding="utf-8")
                for slug in ("x-research", "pack-main", "pack-sub"):
                    _write_skill(ws_a / folder, slug, f"# {slug} openbot\n")
            _write_skill(ws_a / ".claude" / "skills", "sample-skill", "# sample-skill\n")

            lock_file = ws_a / ".openbot" / "skills-lock.json"
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            lock_bytes = (
                json.dumps(
                    {
                        "version": 1,
                        "skills": {
                            "id-x": {"skillId": "id-x", "slug": "x-research"},
                            "id-pack": {
                                "skillId": "id-pack",
                                "slug": "pack-main",
                                "folders": ["pack-sub"],
                            },
                        },
                    },
                    indent=2,
                )
                + "\n"
            ).encode("utf-8")
            lock_file.write_bytes(lock_bytes)

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            exp1 = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(exp1.changed)
            cache_skills_root = cfg_dir / "skills" / ".cache" / "agent-a" / "skills"
            self.assertEqual(
                sorted(p.name for p in cache_skills_root.iterdir()),
                ["pack-main", "pack-sub", "sample-skill", "x-research"],
            )
            self.assertFalse((cache_skills_root / "openbot-data").exists())

            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual(agent_a["skills"], [])

            (ws_a / ".agents" / "skills" / "x-research" / "SKILL.md").write_text(
                "# edited in workspace\n",
                encoding="utf-8",
            )
            exp_refresh = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(exp_refresh.changed)
            self.assertEqual(
                (cache_skills_root / "x-research" / "SKILL.md").read_text(encoding="utf-8"),
                "# edited in workspace\n",
            )
            self.assertEqual(json.loads(meta_file.read_text(encoding="utf-8"))["skills"], [])
            exp_repeat = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertFalse(exp_repeat.changed)

            shutil.rmtree(cfg_dir / "skills" / ".cache")
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            (ws_a / ".agents" / "skills" / "x-research" / "SKILL.md").write_text(
                "# x-research openbot\n",
                encoding="utf-8",
            )

            lib_skill = cfg_dir / "skills" / "category-a" / "shared-tool"
            (lib_skill / "scripts").mkdir(parents=True)
            (lib_skill / "SKILL.md").write_text("# shared-tool v1\n", encoding="utf-8")
            script_path = lib_skill / "scripts" / "check.sh"
            script_path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            if os.name == "posix":
                os.chmod(script_path, 0o755)

            agent_a["skills"] = ["shared-tool"]
            meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

            p1 = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(len(p1.operations), 1)
            self.assertEqual([c.field for c in p1.operations[0].changes], ["skills"])

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            for base in (ws_a / ".agents" / "skills", ws_a / ".claude" / "skills"):
                installed_md = base / "shared-tool" / "SKILL.md"
                installed_sh = base / "shared-tool" / "scripts" / "check.sh"
                self.assertEqual(installed_md.read_text(encoding="utf-8"), "# shared-tool v1\n")
                self.assertEqual(installed_sh.read_text(encoding="utf-8"), "#!/bin/sh\necho ok\n")
                if os.name == "posix":
                    self.assertTrue(stat.S_IMODE(installed_sh.stat().st_mode) & stat.S_IXUSR)

            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            _, managed_map = load_binding_state(cfg_dir, data_dir)
            self.assertEqual(managed_map, {"agent-a": ("shared-tool",)})

            (lib_skill / "SKILL.md").write_text("# shared-tool v2\n", encoding="utf-8")
            p2 = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(len(p2.operations), 1)
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertEqual(
                (ws_a / ".claude" / "skills" / "shared-tool" / "SKILL.md").read_text(encoding="utf-8"),
                "# shared-tool v2\n",
            )

            for folder in (".agents/skills", ".claude/skills"):
                (ws_a / folder / "x-research" / "SKILL.md").write_text("# customized x-research\n", encoding="utf-8")
            (ws_a / ".agents" / "skills" / "sample-skill" / "SKILL.md").write_text(
                "# customized sample-skill\n",
                encoding="utf-8",
            )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            disabled_shared = ws_a / ".openbot" / "skills-disabled" / "shared-tool"
            disabled_shared.mkdir(parents=True)
            (disabled_shared / "SKILL.md").write_text("# disabled managed\n", encoding="utf-8")
            disabled_x = ws_a / ".openbot" / "skills-disabled" / "x-research"
            disabled_x.mkdir(parents=True)
            (disabled_x / "SKILL.md").write_text("# disabled openbot\n", encoding="utf-8")

            agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
            agent_a["skills"] = []
            meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")
            (lib_skill / "scripts" / "check.sh").unlink()
            (lib_skill / "scripts").rmdir()
            (lib_skill / "SKILL.md").unlink()
            lib_skill.rmdir()

            p3 = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(len(p3.operations), 1)
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertFalse((ws_a / ".agents" / "skills" / "shared-tool").exists())
            self.assertFalse((ws_a / ".claude" / "skills" / "shared-tool").exists())
            self.assertFalse(disabled_shared.exists())
            self.assertTrue(disabled_x.is_dir())
            self.assertEqual(lock_file.read_bytes(), lock_bytes)
            for slug in ("openbot-data", "x-research", "pack-main", "pack-sub", "sample-skill"):
                self.assertTrue((ws_a / ".agents" / "skills" / slug / "SKILL.md").is_file())
            self.assertTrue((ws_a / ".agents" / "skills" / "openbot-data" / SKILL_OWNERSHIP_MARKER).is_file())
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            _, managed_after = load_binding_state(cfg_dir, data_dir)
            self.assertEqual(managed_after, {})

            exp_before_prune = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(exp_before_prune.changed)
            self.assertTrue((cfg_dir / "skills" / ".cache").is_dir())

            for folder in (".agents/skills", ".claude/skills"):
                for slug in ("x-research", "pack-main", "pack-sub", "sample-skill"):
                    target_dir = ws_a / folder / slug
                    if target_dir.exists():
                        shutil.rmtree(target_dir)
            exp_prune_cache = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(exp_prune_cache.changed)
            self.assertFalse((cfg_dir / "skills" / ".cache").exists())
            exp_prune_repeat = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertFalse(exp_prune_repeat.changed)

    def test_skill_reference_validation_rejects_legacy_cache_missing_and_malformed_refs(self) -> None:
        password = "skills-validate-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            dup_skill = _write_skill(cfg_dir / "skills" / "category-a", "dup-skill", "# dup\n")
            _ = dup_skill
            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            base_agent_a = json.loads(meta_file.read_text(encoding="utf-8"))

            nfd_slug = unicodedata.normalize("NFD", "café")
            invalid_lists = [
                [".cache/agent-a/skills/sample-skill"],
                ["nonexistent-skill"],
                ["dup-skill", "dup-skill"],
                [nfd_slug],
                ["category/sub"],
                ["category\\sub"],
                ["."],
                [".."],
                [""],
            ]
            for bad_skills in invalid_lists:
                bad_agent = json.loads(json.dumps(base_agent_a))
                bad_agent["skills"] = bad_skills
                meta_file.write_text(json.dumps(bad_agent, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=repr(bad_skills)):
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

    def test_builtin_and_skills_lock_collisions_fail_in_plan_and_sync(self) -> None:
        password = "skills-collision-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            ws_a = data_dir / "workspaces" / "agent-a"
            builtin_claude = _write_skill(ws_a / ".claude" / "skills", "openbot-data", "# builtin\n")
            (builtin_claude / SKILL_OWNERSHIP_MARKER).write_text("{}\n", encoding="utf-8")
            lib_builtin = _write_skill(cfg_dir / "skills" / "category-b", "openbot-data", "# user override\n")

            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            base_agent_a = json.loads(meta_file.read_text(encoding="utf-8"))

            builtin_agent = json.loads(json.dumps(base_agent_a))
            builtin_agent["skills"] = ["openbot-data"]
            meta_file.write_text(json.dumps(builtin_agent, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PlanError) as builtin_plan_ctx:
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertIn("OpenBot-managed skill", str(builtin_plan_ctx.exception))

            with self.assertRaises(ApplyError) as builtin_apply_ctx:
                sync_agent_workspace_skills(ws_a, {"openbot-data": lib_builtin}, set())
            self.assertIn("OpenBot-managed skill", str(builtin_apply_ctx.exception))
            self.assertFalse((ws_a / ".agents" / "skills" / "openbot-data").exists())

            (ws_a / ".openbot").mkdir(parents=True, exist_ok=True)
            (ws_a / ".openbot" / "skills-lock.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "skills": {
                            "id-x": {"slug": "X-Research"},
                            "id-pack": {"slug": "pack-main", "folders": ["pack-sub"]},
                            "id-disabled": {"slug": "disabled-locked"},
                            "id-nfd": {"slug": unicodedata.normalize("NFD", "café")},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            _write_skill(ws_a / ".agents" / "skills", "x-research", "# installed\n")

            collision_cases = [
                ("x-research", _write_skill(cfg_dir / "skills" / "cat", "x-research", "# shared x\n")),
                ("pack-sub", _write_skill(cfg_dir / "skills" / "cat", "pack-sub", "# shared sub\n")),
                ("disabled-locked", _write_skill(cfg_dir / "skills" / "cat", "disabled-locked", "# shared dis\n")),
                (
                    unicodedata.normalize("NFC", "café"),
                    _write_skill(
                        cfg_dir / "skills" / "cat",
                        unicodedata.normalize("NFC", "café"),
                        "# shared cafe\n",
                    ),
                ),
            ]
            for slug, source_dir in collision_cases:
                agent_payload = json.loads(json.dumps(base_agent_a))
                agent_payload["skills"] = [slug]
                meta_file.write_text(json.dumps(agent_payload, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=slug) as lock_plan_ctx:
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertIn("OpenBot-installed skill", str(lock_plan_ctx.exception))

                with self.assertRaises(ApplyError, msg=slug) as lock_apply_ctx:
                    sync_agent_workspace_skills(ws_a, {slug: source_dir}, set())
                self.assertIn("OpenBot-installed skill", str(lock_apply_ctx.exception))
                self.assertFalse((ws_a / ".claude" / "skills" / slug).exists())

            extra_shared = _write_skill(cfg_dir / "skills" / "cat", "clean-extra", "# clean\n")
            with self.assertRaises(ApplyError):
                sync_agent_workspace_skills(
                    ws_a,
                    {"clean-extra": extra_shared, "x-research": collision_cases[0][1]},
                    set(),
                )
            self.assertFalse((ws_a / ".agents" / "skills" / "clean-extra").exists())
            self.assertFalse((ws_a / ".claude" / "skills" / "clean-extra").exists())

    def test_corrupt_or_symlink_skills_lock_fails_across_plan_apply_and_export(self) -> None:
        password = "skills-lock-err-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            ws_a = data_dir / "workspaces" / "agent-a"
            shared_tool = _write_skill(cfg_dir / "skills" / "cat", "shared-tool", "# shared\n")
            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
            agent_a["skills"] = ["shared-tool"]
            meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

            outside = root / "outside-lock.json"
            outside.write_text('{"version":1,"skills":{}}', encoding="utf-8")
            outside_dir = root / "outside-meta"
            outside_dir.mkdir()

            meta_dir = ws_a / ".openbot"
            meta_dir.symlink_to(outside_dir)
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            with self.assertRaises(ApplyError):
                sync_agent_workspace_skills(ws_a, {"shared-tool": shared_tool}, set())
            with self.assertRaises(ExportError):
                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            meta_dir.unlink()
            meta_dir.mkdir()
            lock_file = meta_dir / "skills-lock.json"
            lock_file.symlink_to(outside)
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            with self.assertRaises(ApplyError):
                sync_agent_workspace_skills(ws_a, {"shared-tool": shared_tool}, set())
            with self.assertRaises(ExportError):
                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            lock_file.unlink()
            for bad_content in ("{not json", '{"version":1}', '{"version":1,"skills":[]}'):
                lock_file.write_text(bad_content, encoding="utf-8")
                with self.assertRaises(PlanError, msg=bad_content):
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                with self.assertRaises(ApplyError, msg=bad_content):
                    sync_agent_workspace_skills(ws_a, {"shared-tool": shared_tool}, set())
                with self.assertRaises(ExportError, msg=bad_content):
                    export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

    def test_previously_managed_skill_adopted_by_skills_lock_is_not_deleted(self) -> None:
        password = "skills-adopted-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            _write_skill(cfg_dir / "skills" / "cat", "adopted-tool", "# adopted\n")
            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
            agent_a["skills"] = ["adopted-tool"]
            meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            ws_a = data_dir / "workspaces" / "agent-a"
            meta_dir = ws_a / ".openbot"
            meta_dir.mkdir(parents=True, exist_ok=True)
            lock_file = meta_dir / "skills-lock.json"
            lock_bytes = json.dumps({"version": 1, "skills": {"id-1": {"slug": "adopted-tool"}}}).encode("utf-8")
            lock_file.write_bytes(lock_bytes)
            disabled_dir = meta_dir / "skills-disabled" / "adopted-tool"
            disabled_dir.mkdir(parents=True)
            (disabled_dir / "SKILL.md").write_text("# disabled adopted\n", encoding="utf-8")

            agent_a["skills"] = []
            meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

            p = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(p.operations, ())

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertTrue((ws_a / ".agents" / "skills" / "adopted-tool" / "SKILL.md").is_file())
            self.assertTrue((ws_a / ".claude" / "skills" / "adopted-tool" / "SKILL.md").is_file())
            self.assertTrue((disabled_dir / "SKILL.md").is_file())
            self.assertEqual(lock_file.read_bytes(), lock_bytes)

    def test_classify_workspace_skills_partitions_managed_cached_and_excludes_builtins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            shared_dir = Path(tmp) / "shared"
            shared_managed = _write_skill(shared_dir, "shared-managed", "# shared\n")
            shared_locked = _write_skill(shared_dir, "locked-one", "# shared locked\n")
            shared_builtin = _write_skill(shared_dir, "openbot-data", "# shared builtin\n")
            shared_skills = {
                "shared-managed": shared_managed,
                "locked-one": shared_locked,
                "openbot-data": shared_builtin,
            }

            builtin_a = _write_skill(ws / ".agents" / "skills", "openbot-data", "# builtin\n")
            (builtin_a / SKILL_OWNERSHIP_MARKER).write_text("{}", encoding="utf-8")

            builtin_c = _write_skill(ws / ".claude" / "skills", "claude-builtin", "# builtin\n")
            (builtin_c / SKILL_OWNERSHIP_MARKER).write_text("{}", encoding="utf-8")
            _write_skill(ws / ".agents" / "skills", "claude-builtin", "# same slug\n")

            ws_managed = _write_skill(ws / ".agents" / "skills", "shared-managed", "# ws managed\n")
            _write_skill(ws / ".claude" / "skills", "shared-managed", "# claude copy\n")
            ws_locked = _write_skill(ws / ".agents" / "skills", "locked-one", "# locked\n")
            ws_pack_sub = _write_skill(ws / ".claude" / "skills", "pack-sub", "# locked folder\n")
            (ws / ".openbot").mkdir()
            (ws / ".openbot" / "skills-lock.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "skills": {
                            "k1": {"slug": "Locked-One"},
                            "k2": {"slug": "pack-main", "folders": ["Pack-Sub"]},
                        },
                    }
                ),
                encoding="utf-8",
            )

            (ws / ".agents" / "skills" / "no-doc").mkdir(parents=True)
            a_skill = _write_skill(ws / ".claude" / "skills", "a-skill", "# a\n")
            z_skill = _write_skill(ws / ".agents" / "skills", "z-skill", "# z\n")

            managed, cached = classify_workspace_skills(str(ws), shared_skills)
            self.assertEqual(managed, {"shared-managed": ws_managed})
            self.assertEqual(
                cached,
                {
                    "a-skill": a_skill,
                    "locked-one": ws_locked,
                    "pack-sub": ws_pack_sub,
                    "z-skill": z_skill,
                },
            )

    def test_randomized_skills_property_convergence(self) -> None:
        rng = random.Random(12345)
        password = "prop-skills-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            for folder in (".agents/skills", ".claude/skills"):
                builtin = _write_skill(ws_a / folder, "openbot-data", "# builtin\n")
                (builtin / SKILL_OWNERSHIP_MARKER).write_text('{"managed":true}\n', encoding="utf-8")
                _write_skill(ws_a / folder, "x-research", "# x-research openbot\n")
                _write_skill(ws_a / folder, "pack-main", "# pack-main openbot\n")
                _write_skill(ws_a / folder, "pack-sub", "# pack-sub openbot\n")
                _write_skill(ws_a / folder, "locked-overlap", "# locked-overlap openbot\n")
            _write_skill(ws_a / ".claude" / "skills", "sample-skill", "# sample-skill\n")
            _write_skill(ws_a / ".agents" / "skills", "loose-local", "# loose-local\n")
            _write_skill(ws_a / ".claude" / "skills", "loose-local", "# loose-local\n")

            meta_dir = ws_a / ".openbot"
            meta_dir.mkdir(parents=True, exist_ok=True)
            lock_file = meta_dir / "skills-lock.json"
            lock_bytes = (
                json.dumps(
                    {
                        "version": 1,
                        "skills": {
                            "id-x": {"skillId": "id-x", "slug": "x-research"},
                            "id-pack": {
                                "skillId": "id-pack",
                                "slug": "pack-main",
                                "folders": ["pack-sub"],
                            },
                            "id-overlap": {"skillId": "id-overlap", "slug": "locked-overlap"},
                        },
                    },
                    indent=2,
                )
                + "\n"
            ).encode("utf-8")
            lock_file.write_bytes(lock_bytes)

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            shared_pool = ("shared-alpha", "shared-beta")
            _write_skill(cfg_dir / "skills" / "core", "locked-overlap", "# unused library overlap\n")
            for slug in shared_pool:
                _write_skill(cfg_dir / "skills" / "core", slug, f"# {slug} init\n")

            for step in range(12):
                for slug in shared_pool:
                    if rng.random() < 0.4:
                        _write_skill(cfg_dir / "skills" / "core", slug, f"# {slug} step {step}\n")
                    if (ws_a / ".agents" / "skills" / slug).exists() and rng.random() < 0.3:
                        ddir = meta_dir / "skills-disabled" / slug
                        ddir.mkdir(parents=True, exist_ok=True)
                        (ddir / "SKILL.md").write_text(f"# disabled {slug} {step}\n", encoding="utf-8")

                locked_overlap_content = f"# locked-overlap local {step}\n"
                loose_content = f"# loose-local edit {step}\n"
                for folder in (".agents/skills", ".claude/skills"):
                    (ws_a / folder / "locked-overlap" / "SKILL.md").write_text(
                        locked_overlap_content,
                        encoding="utf-8",
                    )
                    (ws_a / folder / "loose-local" / "SKILL.md").write_text(
                        loose_content,
                        encoding="utf-8",
                    )

                desired_shared = sorted(s for s in shared_pool if rng.random() < 0.5)
                meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
                agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
                agent_a["skills"] = list(desired_shared)
                meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=data_dir / "workspaces",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )

                post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post.operations, (), f"step={step}: {post.operations}")
                self.assertEqual(post.local_fingerprint, post.remote_fingerprint)

                exp = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                exp_repeat = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertFalse(exp_repeat.changed)

                cache_skills_dir = cfg_dir / "skills" / ".cache" / "agent-a" / "skills"
                expected_cached = {
                    "x-research": "# x-research openbot\n",
                    "pack-main": "# pack-main openbot\n",
                    "pack-sub": "# pack-sub openbot\n",
                    "locked-overlap": locked_overlap_content,
                    "sample-skill": "# sample-skill\n",
                    "loose-local": loose_content,
                }
                self.assertEqual(
                    sorted(p.name for p in cache_skills_dir.iterdir()),
                    sorted(expected_cached.keys()),
                )
                for c_slug, expected_text in expected_cached.items():
                    self.assertEqual(
                        (cache_skills_dir / c_slug / "SKILL.md").read_text(encoding="utf-8"),
                        expected_text,
                    )

                exported_a = json.loads(meta_file.read_text(encoding="utf-8"))
                self.assertEqual(exported_a["skills"], desired_shared)
                post_export = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post_export.operations, ())
                self.assertEqual(post_export.local_fingerprint, post_export.remote_fingerprint)

                shutil.rmtree(cfg_dir / "skills" / ".cache")
                post_no_cache = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertEqual(post_no_cache.operations, ())
                self.assertEqual(post_no_cache.local_fingerprint, post_no_cache.remote_fingerprint)
                _ = exp

                for folder in (".agents/skills", ".claude/skills"):
                    self.assertTrue((ws_a / folder / "openbot-data" / SKILL_OWNERSHIP_MARKER).is_file())
                    self.assertEqual(
                        (ws_a / folder / "x-research" / "SKILL.md").read_text(encoding="utf-8"),
                        "# x-research openbot\n",
                    )
                    self.assertEqual(
                        (ws_a / folder / "pack-main" / "SKILL.md").read_text(encoding="utf-8"),
                        "# pack-main openbot\n",
                    )
                    self.assertEqual(
                        (ws_a / folder / "pack-sub" / "SKILL.md").read_text(encoding="utf-8"),
                        "# pack-sub openbot\n",
                    )
                    self.assertEqual(
                        (ws_a / folder / "locked-overlap" / "SKILL.md").read_text(encoding="utf-8"),
                        locked_overlap_content,
                    )
                    self.assertEqual(
                        (ws_a / folder / "loose-local" / "SKILL.md").read_text(encoding="utf-8"),
                        loose_content,
                    )
                    for s_slug in desired_shared:
                        expected_md = (cfg_dir / "skills" / "core" / s_slug / "SKILL.md").read_text(
                            encoding="utf-8"
                        )
                        self.assertEqual(
                            (ws_a / folder / s_slug / "SKILL.md").read_text(encoding="utf-8"),
                            expected_md,
                        )
                    for dropped in set(shared_pool) - set(desired_shared):
                        self.assertFalse((ws_a / folder / dropped).exists())

                self.assertEqual(lock_file.read_bytes(), lock_bytes)
                for dropped in set(shared_pool) - set(desired_shared):
                    self.assertFalse((meta_dir / "skills-disabled" / dropped).exists())

    def test_multi_agent_shared_skill_overwrite_conflict_tie_and_convergence(self) -> None:
        password = "multi-agent-skills-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            ws_b = data_dir / "workspaces" / "agent-b"
            ws_b.mkdir(parents=True)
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

            cfg_dir = root / "repo-cfg"
            lib_shared = _write_skill(cfg_dir / "skills" / "core", "shared-tool", "# v1\n")
            lib_agreed = _write_skill(cfg_dir / "skills" / "core", "agreed-tool", "# v1\n")
            lib_tied = _write_skill(cfg_dir / "skills" / "core", "tied-tool", "# v1\n")

            ws_a_shared = _write_skill(ws_a / ".agents" / "skills", "shared-tool", "# v1\n")
            ws_b_shared = _write_skill(ws_b / ".agents" / "skills", "shared-tool", "# v2 from b\n")
            os.utime(ws_a_shared / "SKILL.md", ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            os.utime(ws_b_shared / "SKILL.md", ns=(1_700_000_100_000_000_000, 1_700_000_100_000_000_000))

            _write_skill(ws_a / ".agents" / "skills", "agreed-tool", "# v2 agreed\n")
            _write_skill(ws_b / ".agents" / "skills", "agreed-tool", "# v2 agreed\n")

            ws_a_tied = _write_skill(ws_a / ".agents" / "skills", "tied-tool", "# v2 from a\n")
            ws_b_tied = _write_skill(ws_b / ".agents" / "skills", "tied-tool", "# v3 from b\n")
            tie_ns = 1_700_000_200_000_000_000
            for path in (ws_a_tied / "SKILL.md", ws_b_tied / "SKILL.md", ws_a_tied, ws_b_tied):
                os.utime(path, ns=(tie_ns, tie_ns))

            exp1 = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(exp1.changed)
            self.assertEqual((lib_agreed / "SKILL.md").read_text(encoding="utf-8"), "# v2 agreed\n")
            self.assertEqual((lib_shared / "SKILL.md").read_text(encoding="utf-8"), "# v2 from b\n")
            self.assertEqual((lib_tied / "SKILL.md").read_text(encoding="utf-8"), "# v2 from a\n")
            self.assertEqual(
                exp1.warnings,
                (
                    "managed skill 'agreed-tool' in agents 'agent-a', 'agent-b' differs from library copy; "
                    "library copy overwritten",
                    "managed skill 'shared-tool' differs across agents ('agent-a', 'agent-b'); "
                    "library copy overwritten from most recently modified agent 'agent-b'",
                    "managed skill 'tied-tool' differs across agents ('agent-a', 'agent-b'); "
                    "library copy overwritten from agent 'agent-a' (mtime tie)",
                ),
            )

            exp2 = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertFalse(exp2.changed)
            self.assertEqual((lib_agreed / "SKILL.md").read_text(encoding="utf-8"), "# v2 agreed\n")
            self.assertEqual((lib_shared / "SKILL.md").read_text(encoding="utf-8"), "# v2 from b\n")
            self.assertEqual((lib_tied / "SKILL.md").read_text(encoding="utf-8"), "# v2 from a\n")
            self.assertEqual(
                exp2.warnings,
                (
                    "managed skill 'shared-tool' differs across agents ('agent-a', 'agent-b'); "
                    "library copy already matches most recently modified agent 'agent-b'",
                    "managed skill 'tied-tool' differs across agents ('agent-a', 'agent-b'); "
                    "library copy already matches agent 'agent-a' (mtime tie)",
                ),
            )

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            exp3 = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertFalse(exp3.changed)
            self.assertEqual(exp3.warnings, ())
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

    def test_export_shared_skill_updates_rejects_escape_and_rolls_back_on_swap_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "cfg"
            lib_a = _write_skill(cfg_dir / "skills" / "core", "skill-a", "# orig a\n")
            lib_b = _write_skill(cfg_dir / "skills" / "core", "skill-b", "# orig b\n")
            src_a = _write_skill(root / "src", "skill-a", "# new a\n")
            src_b = _write_skill(root / "src", "skill-b", "# new b\n")

            outside = _write_skill(root / "outside", "escaped", "# outside\n")
            with self.assertRaises(ExportError):
                export_shared_skill_updates(
                    cfg_dir,
                    {"escaped": outside},
                    (("escaped", src_a),),
                )
            self.assertEqual((outside / "SKILL.md").read_text(encoding="utf-8"), "# outside\n")

            real_replace = os.replace
            call_count = 0

            def fail_on_fourth_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
                nonlocal call_count
                call_count += 1
                if call_count == 4:
                    raise OSError("simulated swap failure")
                real_replace(src, dst)

            with mock.patch("openbot_setup.skills.os.replace", side_effect=fail_on_fourth_replace):
                with self.assertRaises(OSError):
                    export_shared_skill_updates(
                        cfg_dir,
                        {"skill-a": lib_a, "skill-b": lib_b},
                        (("skill-a", src_a), ("skill-b", src_b)),
                    )

            self.assertEqual((lib_a / "SKILL.md").read_text(encoding="utf-8"), "# orig a\n")
            self.assertEqual((lib_b / "SKILL.md").read_text(encoding="utf-8"), "# orig b\n")
            leftover_temp = [
                p.name
                for p in (cfg_dir / "skills" / "core").iterdir()
                if p.name.startswith(".skill-")
            ]
            self.assertEqual(leftover_temp, [])

    def test_randomized_multi_agent_export_overwrite_property_invariants(self) -> None:
        rng = random.Random(67890)
        password = "prop-overwrite-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            ws_b = data_dir / "workspaces" / "agent-b"
            ws_b.mkdir(parents=True)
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

            cfg_dir = root / "repo-cfg"
            slugs = ("skill-alpha", "skill-beta")
            lib_dirs = {
                slug: _write_skill(cfg_dir / "skills" / "core", slug, f"# {slug} init\n")
                for slug in slugs
            }
            unused_lib = _write_skill(cfg_dir / "skills" / "core", "unused-skill", "# unused\n")
            locked_lib = _write_skill(cfg_dir / "skills" / "core", "locked-skill", "# locked lib\n")
            (ws_a / ".openbot").mkdir(parents=True, exist_ok=True)
            (ws_a / ".openbot" / "skills-lock.json").write_text(
                json.dumps({"version": 1, "skills": {"id-lock": {"slug": "locked-skill"}}}),
                encoding="utf-8",
            )
            _write_skill(ws_a / ".agents" / "skills", "locked-skill", "# locked ws\n")

            base_ns = 1_700_000_000_000_000_000
            for step in range(15):
                for slug in slugs:
                    if rng.random() < 0.4:
                        _write_skill(cfg_dir / "skills" / "core", slug, f"# {slug} lib {step}\n")
                    for idx, ws in enumerate((ws_a, ws_b)):
                        agents_dir = ws / ".agents" / "skills" / slug
                        claude_dir = ws / ".claude" / "skills" / slug
                        mode = rng.choice(("keep", "edit", "remove"))
                        if mode == "remove":
                            for d in (agents_dir, claude_dir):
                                if d.exists():
                                    shutil.rmtree(d)
                        elif mode == "edit":
                            text = f"# {slug} ws-{idx} step-{step} v{rng.randint(0, 2)}\n"
                            _write_skill(ws / ".agents" / "skills", slug, text)
                            ts = base_ns + (step * 10 + rng.randint(1, 9)) * 1_000_000_000
                            os.utime(agents_dir / "SKILL.md", ns=(ts, ts))
                            os.utime(agents_dir, ns=(ts, ts))

                manifests_before = {
                    slug: skill_tree_manifest(lib_dirs[slug]) for slug in slugs
                }
                exp1 = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                manifests_after_first = {
                    slug: skill_tree_manifest(lib_dirs[slug]) for slug in slugs
                }
                if manifests_after_first != manifests_before:
                    self.assertTrue(exp1.changed, f"step={step}: library changed but changed=False")
                    self.assertTrue(exp1.warnings, f"step={step}: library changed without warning")

                exp2 = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                self.assertFalse(exp2.changed, f"step={step}: second export was not idempotent")
                self.assertEqual(
                    {slug: skill_tree_manifest(lib_dirs[slug]) for slug in slugs},
                    manifests_after_first,
                )
                self.assertEqual((unused_lib / "SKILL.md").read_text(encoding="utf-8"), "# unused\n")
                self.assertEqual((locked_lib / "SKILL.md").read_text(encoding="utf-8"), "# locked lib\n")

                if step % 3 == 0:
                    apply_openbot(
                        config_dir=cfg_dir,
                        openbot_data_dir=data_dir,
                        vault_key=password,
                        auto_approve=True,
                        agents_root=data_dir / "workspaces",
                        output_stream=io.StringIO(),
                        error_stream=io.StringIO(),
                    )
                    self.assertEqual(
                        plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                        (),
                    )
                    exp_clean = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                    self.assertFalse(exp_clean.changed)
                    self.assertEqual(exp_clean.warnings, ())

    def test_gitignore_excludes_artifacts_in_export_and_plan_for_oss_finder(self) -> None:
        password = "gitignore-repro-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            cfg_dir = repo / "default"
            cfg_dir.mkdir(parents=True)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            (repo / ".gitignore").write_text(
                "**/skills/.*\n**/skills/**/.cache/\n__pycache__/\n*.py[cod]\n.venv/\nnode_modules/\n",
                encoding="utf-8",
            )
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            repo_oss = _write_skill(cfg_dir / "skills" / "research", "oss-finder", "# oss-finder\n")
            (repo_oss / "scripts").mkdir(parents=True)
            (repo_oss / "scripts" / "gh_client.py").write_text("print('ok')\n", encoding="utf-8")
            stale_repo_pyc = repo_oss / "scripts" / "__pycache__" / "stale.cpython-311.pyc"
            stale_repo_pyc.parent.mkdir(parents=True)
            stale_repo_pyc.write_bytes(b"stale-pyc")

            ws_a = data_dir / "workspaces" / "agent-a"
            for folder in (".agents/skills", ".claude/skills"):
                ws_oss = _write_skill(ws_a / folder, "oss-finder", "# oss-finder\n")
                (ws_oss / "scripts").mkdir(parents=True)
                (ws_oss / "scripts" / "gh_client.py").write_text("print('ok')\n", encoding="utf-8")

            ws_agents_oss = ws_a / ".agents" / "skills" / "oss-finder"
            pyc = ws_agents_oss / "scripts" / "__pycache__" / "gh_client.cpython-311.pyc"
            pyc.parent.mkdir(parents=True)
            pyc.write_bytes(b"\x01\x02pyc")
            venv_link = ws_agents_oss / ".venv" / "bin" / "python"
            venv_link.parent.mkdir(parents=True)
            venv_link.symlink_to("/usr/bin/python3")

            local_helper = _write_skill(ws_a / ".agents" / "skills", "local-helper", "# local-helper\n")
            (local_helper / "scripts").mkdir(parents=True)
            (local_helper / "scripts" / "run.py").write_text("print('run')\n", encoding="utf-8")
            helper_pyc = local_helper / "scripts" / "__pycache__" / "run.cpython-311.pyc"
            helper_pyc.parent.mkdir(parents=True)
            helper_pyc.write_bytes(b"helper-pyc")
            helper_venv = local_helper / ".venv" / "bin" / "python"
            helper_venv.parent.mkdir(parents=True)
            helper_venv.symlink_to("/usr/bin/python3")
            helper_cache = local_helper / ".cache" / "tmp.json"
            helper_cache.parent.mkdir(parents=True)
            helper_cache.write_text('{"tmp":true}\n', encoding="utf-8")

            exp = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertTrue(exp.changed)
            self.assertEqual(
                list((repo_oss / "scripts" / "__pycache__").iterdir()),
                [stale_repo_pyc],
            )
            self.assertFalse((repo_oss / ".venv").exists())

            cached_helper = cfg_dir / "skills" / ".cache" / "agent-a" / "skills" / "local-helper"
            self.assertEqual((cached_helper / "SKILL.md").read_text(encoding="utf-8"), "# local-helper\n")
            self.assertEqual((cached_helper / "scripts" / "run.py").read_text(encoding="utf-8"), "print('run')\n")
            self.assertFalse((cached_helper / "scripts" / "__pycache__").exists())
            self.assertFalse((cached_helper / ".venv").exists())
            self.assertFalse((cached_helper / ".cache").exists())

            plan = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(plan.operations, ())
            self.assertEqual(plan.local_fingerprint, plan.remote_fingerprint)

    def test_gitignore_apply_preserves_ignored_artifacts_and_keeps_running_guard(self) -> None:
        password = "gitignore-apply-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            cfg_dir = repo / "default"
            cfg_dir.mkdir(parents=True)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            (repo / ".gitignore").write_text(
                "**/skills/.*\n**/skills/**/.cache/\n__pycache__/\n*.py[cod]\n.venv/\nnode_modules/\n",
                encoding="utf-8",
            )
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            repo_oss = _write_skill(cfg_dir / "skills" / "research", "oss-finder", "# oss-finder v1\n")
            (repo_oss / "scripts" / "sub" / "obsolete_dir").mkdir(parents=True)
            (repo_oss / "scripts" / "finder.py").write_text("print('v1')\n", encoding="utf-8")
            (repo_oss / "scripts" / "obsolete.py").write_text("print('old')\n", encoding="utf-8")
            (repo_oss / "scripts" / "sub" / "obsolete_dir" / "old.py").write_text("print('oldsub')\n", encoding="utf-8")

            ws_a = data_dir / "workspaces" / "agent-a"
            for folder in (".agents/skills", ".claude/skills"):
                ws_oss = _write_skill(ws_a / folder, "oss-finder", "# oss-finder v1\n")
                (ws_oss / "scripts" / "sub" / "obsolete_dir").mkdir(parents=True)
                (ws_oss / "scripts" / "finder.py").write_text("print('v1')\n", encoding="utf-8")
                (ws_oss / "scripts" / "obsolete.py").write_text("print('old')\n", encoding="utf-8")
                (ws_oss / "scripts" / "sub" / "obsolete_dir" / "old.py").write_text("print('oldsub')\n", encoding="utf-8")

            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            repo_pyc = repo_oss / "scripts" / "__pycache__" / "repo_only.cpython-311.pyc"
            repo_pyc.parent.mkdir(parents=True)
            repo_pyc.write_bytes(b"repo-pyc")

            ws_agents_oss = ws_a / ".agents" / "skills" / "oss-finder"
            ws_claude_oss = ws_a / ".claude" / "skills" / "oss-finder"
            keep_pyc = ws_agents_oss / "scripts" / "__pycache__" / "gh_client.cpython-311.pyc"
            keep_pyc.parent.mkdir(parents=True)
            keep_pyc.write_bytes(b"keep-pyc-bytes")
            keep_venv = ws_agents_oss / ".venv" / "bin" / "python"
            keep_venv.parent.mkdir(parents=True)
            keep_venv.symlink_to("/usr/bin/python3")
            keep_nested_pyc = ws_agents_oss / "scripts" / "sub" / "obsolete_dir" / "__pycache__" / "keep.pyc"
            keep_nested_pyc.parent.mkdir(parents=True)
            keep_nested_pyc.write_bytes(b"nested-pyc")

            (repo_oss / "SKILL.md").write_text("# oss-finder v2\n", encoding="utf-8")
            (repo_oss / "scripts" / "finder.py").write_text("print('v2')\n", encoding="utf-8")
            check_sh = repo_oss / "scripts" / "check.sh"
            check_sh.write_text("#!/bin/sh\necho check\n", encoding="utf-8")
            if os.name == "posix":
                os.chmod(check_sh, 0o755)
            (repo_oss / "scripts" / "obsolete.py").unlink()
            (repo_oss / "scripts" / "sub" / "obsolete_dir" / "old.py").unlink()
            (repo_oss / "scripts" / "sub" / "obsolete_dir").rmdir()

            marker = data_dir / RUN_MARKER_FILENAME
            marker.write_text(
                json.dumps({"state": "running", "heartbeatAt": int(time.time() * 1000)}),
                encoding="utf-8",
            )
            with self.assertRaises(ApplyError) as ctx:
                apply_openbot(
                    config_dir=cfg_dir,
                    openbot_data_dir=data_dir,
                    vault_key=password,
                    auto_approve=True,
                    agents_root=data_dir / "workspaces",
                    output_stream=io.StringIO(),
                    error_stream=io.StringIO(),
                )
            self.assertIn("running", str(ctx.exception))
            marker.unlink()

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            for target in (ws_agents_oss, ws_claude_oss):
                self.assertEqual((target / "SKILL.md").read_text(encoding="utf-8"), "# oss-finder v2\n")
                self.assertEqual((target / "scripts" / "finder.py").read_text(encoding="utf-8"), "print('v2')\n")
                self.assertEqual((target / "scripts" / "check.sh").read_text(encoding="utf-8"), "#!/bin/sh\necho check\n")
                if os.name == "posix":
                    self.assertTrue(stat.S_IMODE((target / "scripts" / "check.sh").stat().st_mode) & stat.S_IXUSR)
                self.assertFalse((target / "scripts" / "obsolete.py").exists())
                self.assertFalse((target / "scripts" / "sub" / "obsolete_dir" / "old.py").exists())

            self.assertEqual(keep_pyc.read_bytes(), b"keep-pyc-bytes")
            self.assertTrue(keep_venv.is_symlink())
            self.assertEqual(os.readlink(keep_venv), "/usr/bin/python3")
            self.assertEqual(keep_nested_pyc.read_bytes(), b"nested-pyc")
            self.assertFalse((ws_claude_oss / "scripts" / "__pycache__").exists())
            self.assertFalse((ws_claude_oss / "scripts" / "sub" / "obsolete_dir").exists())

            post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(post.operations, ())

            meta_path = cfg_dir / "agents" / "agent-a" / "metadata.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["skills"] = []
            meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )
            self.assertFalse(ws_agents_oss.exists())
            self.assertFalse(ws_claude_oss.exists())

    def test_gitignore_force_tracked_negation_blanket_symlinks_and_mtime(self) -> None:
        password = "gitignore-edge-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            cfg_dir = repo / "default"
            cfg_dir.mkdir(parents=True)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            (repo / ".gitignore").write_text(
                "build/\n*.log\n!important.log\n__pycache__/\n*.pyc\n",
                encoding="utf-8",
            )
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            lib_skill = _write_skill(cfg_dir / "skills" / "core", "edge-skill", "# edge v1\n")
            tracked_helper = lib_skill / "build" / "helper.sh"
            tracked_helper.parent.mkdir(parents=True)
            tracked_helper.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-f", str(tracked_helper)], check=True)
            (lib_skill / "build" / "temp.o").write_bytes(b"obj")
            (lib_skill / "debug.log").write_text("dbg\n", encoding="utf-8")
            (lib_skill / "important.log").write_text("imp\n", encoding="utf-8")

            ws_a = data_dir / "workspaces" / "agent-a"
            ws_b = data_dir / "workspaces" / "agent-b"
            ws_b.mkdir(parents=True)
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

            for ws in (ws_a, ws_b):
                for folder in (".agents/skills", ".claude/skills"):
                    ws_s = _write_skill(ws / folder, "edge-skill", "# edge v1\n")
                    (ws_s / "build").mkdir(parents=True)
                    (ws_s / "build" / "helper.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
                    (ws_s / "important.log").write_text("imp\n", encoding="utf-8")
            (ws_a / ".agents" / "skills" / "edge-skill" / "build" / "temp.o").write_bytes(b"ws-obj")
            (ws_a / ".agents" / "skills" / "edge-skill" / "debug.log").write_text("ws-dbg\n", encoding="utf-8")

            exp_init = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(exp_init.warnings, ())
            self.assertFalse(
                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).changed
            )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            (ws_a / ".agents" / "skills" / "edge-skill" / "SKILL.md").write_text("# edge a\n", encoding="utf-8")
            (ws_b / ".agents" / "skills" / "edge-skill" / "SKILL.md").write_text("# edge b\n", encoding="utf-8")
            old_ns = 1_700_000_000_000_000_000
            new_ns = 1_700_000_500_000_000_000
            future_ns = 1_800_000_000_000_000_000
            for path in (ws_a / ".agents" / "skills" / "edge-skill" / "SKILL.md", ws_a / ".agents" / "skills" / "edge-skill"):
                os.utime(path, ns=(old_ns, old_ns))
            for path in (ws_b / ".agents" / "skills" / "edge-skill" / "SKILL.md", ws_b / ".agents" / "skills" / "edge-skill"):
                os.utime(path, ns=(new_ns, new_ns))
            ignored_a = ws_a / ".agents" / "skills" / "edge-skill" / "scripts" / "__pycache__" / "fresh.pyc"
            ignored_a.parent.mkdir(parents=True)
            ignored_a.write_bytes(b"fresh")
            os.utime(ignored_a, ns=(future_ns, future_ns))
            os.utime(ignored_a.parent, ns=(future_ns, future_ns))
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual((lib_skill / "SKILL.md").read_text(encoding="utf-8"), "# edge b\n")
            self.assertFalse((lib_skill / "scripts" / "__pycache__").exists())

            outside = root / "outside.txt"
            outside.write_text("bad\n", encoding="utf-8")
            bad_link = lib_skill / "bad-link.txt"
            bad_link.symlink_to(outside)
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            with self.assertRaises(ExportError):
                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            bad_link.unlink()

            (repo / ".gitignore").write_text("*\n", encoding="utf-8")
            (ws_a / ".agents" / "skills" / "edge-skill" / "SKILL.md").write_text("# edge blanket\n", encoding="utf-8")
            (ws_b / ".agents" / "skills" / "edge-skill" / "SKILL.md").write_text("# edge blanket\n", encoding="utf-8")
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual((lib_skill / "SKILL.md").read_text(encoding="utf-8"), "# edge blanket\n")

            (repo / ".gitignore").write_text("default/skills/\n", encoding="utf-8")
            (ws_a / ".agents" / "skills" / "edge-skill" / "SKILL.md").write_text("# edge skills-dir\n", encoding="utf-8")
            (ws_b / ".agents" / "skills" / "edge-skill" / "SKILL.md").write_text("# edge skills-dir\n", encoding="utf-8")
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual((lib_skill / "SKILL.md").read_text(encoding="utf-8"), "# edge skills-dir\n")

            (repo / ".gitignore").write_text("default/skills/\n__pycache__/\n", encoding="utf-8")
            ignored_repo_link = lib_skill / "scripts" / "__pycache__"
            ignored_repo_link.mkdir(parents=True, exist_ok=True)
            (ignored_repo_link / "x.pyc").write_bytes(b"x")
            self.assertEqual(
                export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).snapshot.agents[0]["skills"],
                ["edge-skill"],
            )

    def test_randomized_gitignore_skill_export_plan_apply_property(self) -> None:
        rng = random.Random(20261219)
        password = "gitignore-prop-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            cfg_dir = repo / "default"
            cfg_dir.mkdir(parents=True)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            (repo / ".gitignore").write_text(
                "**/skills/.*\n**/skills/**/.cache/\n__pycache__/\n*.py[cod]\n.venv/\n*.log\n!important.log\n",
                encoding="utf-8",
            )
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: _encrypt_host_secret(s, password))

            lib_skill = _write_skill(cfg_dir / "skills" / "research", "oss-finder", "# oss init\n")
            (lib_skill / "scripts").mkdir(parents=True)
            (lib_skill / "scripts" / "finder.py").write_text("v = 0\n", encoding="utf-8")

            ws_a = data_dir / "workspaces" / "agent-a"
            for folder in (".agents/skills", ".claude/skills"):
                ws_s = _write_skill(ws_a / folder, "oss-finder", "# oss init\n")
                (ws_s / "scripts").mkdir(parents=True)
                (ws_s / "scripts" / "finder.py").write_text("v = 0\n", encoding="utf-8")

            cached_ws = _write_skill(ws_a / ".agents" / "skills", "local-only", "# local init\n")
            (cached_ws / "scripts").mkdir(parents=True)
            (cached_ws / "scripts" / "tool.py").write_text("t = 0\n", encoding="utf-8")

            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            expected_ignored_agents: dict[str, tuple[str, bytes | str]] = {}
            expected_ignored_claude: dict[str, tuple[str, bytes | str]] = {}
            ignored_specs = [
                ("scripts/__pycache__/mod.cpython-311.pyc", "file"),
                ("run.log", "file"),
                ("scripts/extra.pyc", "file"),
                (".venv/bin/python", "symlink"),
            ]
            tracked_specs = ["scripts/finder.py", "scripts/extra.py", "important.log"]

            def write_ignored(base: Path, rel: str, kind: str, tag: str, store: dict[str, tuple[str, bytes | str]]) -> None:
                target = base / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if kind == "symlink":
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    dest = f"/usr/bin/python3"
                    target.symlink_to(dest)
                    store[rel] = ("symlink", dest)
                else:
                    payload = f"{tag}-{rel}".encode("utf-8")
                    target.write_bytes(payload)
                    store[rel] = ("file", payload)

            ws_agents_oss = ws_a / ".agents" / "skills" / "oss-finder"
            ws_claude_oss = ws_a / ".claude" / "skills" / "oss-finder"
            cached_out = cfg_dir / "skills" / ".cache" / "agent-a" / "skills" / "local-only"

            for step in range(25):
                tag = f"s{step}"
                if rng.random() < 0.7:
                    rel, kind = rng.choice(ignored_specs)
                    write_ignored(ws_agents_oss, rel, kind, f"a-{tag}", expected_ignored_agents)
                if rng.random() < 0.5:
                    rel, kind = rng.choice(ignored_specs)
                    write_ignored(ws_claude_oss, rel, kind, f"c-{tag}", expected_ignored_claude)
                if rng.random() < 0.5:
                    rel, kind = rng.choice(ignored_specs)
                    write_ignored(cached_ws, rel, kind, f"l-{tag}", {})
                if rng.random() < 0.4:
                    rel, kind = rng.choice(ignored_specs)
                    if kind == "file":
                        target = lib_skill / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(f"r-{tag}".encode("utf-8"))

                exp_noise = export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
                for rel, _ in ignored_specs:
                    self.assertFalse((cached_out / rel).exists())
                self.assertEqual(
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                    (),
                )
                _ = exp_noise

                if rng.random() < 0.65:
                    rel = rng.choice(tracked_specs)
                    target = lib_skill / rel
                    if rng.random() < 0.25 and rel != "scripts/finder.py" and target.exists():
                        target.unlink()
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(f"step={step}\n", encoding="utf-8")
                    (lib_skill / "SKILL.md").write_text(f"# oss step {step}\n", encoding="utf-8")

                    apply_openbot(
                        config_dir=cfg_dir,
                        openbot_data_dir=data_dir,
                        vault_key=password,
                        auto_approve=True,
                        agents_root=data_dir / "workspaces",
                        output_stream=io.StringIO(),
                        error_stream=io.StringIO(),
                    )
                    for rel_ign, (kind, expected_val) in expected_ignored_agents.items():
                        path = ws_agents_oss / rel_ign
                        if kind == "symlink":
                            self.assertTrue(path.is_symlink())
                            self.assertEqual(os.readlink(path), expected_val)
                        else:
                            self.assertEqual(path.read_bytes(), expected_val)
                    for rel_ign, (kind, expected_val) in expected_ignored_claude.items():
                        path = ws_claude_oss / rel_ign
                        if kind == "symlink":
                            self.assertTrue(path.is_symlink())
                            self.assertEqual(os.readlink(path), expected_val)
                        else:
                            self.assertEqual(path.read_bytes(), expected_val)
                    for rel_t in tracked_specs:
                        src_t = lib_skill / rel_t
                        for dst_root in (ws_agents_oss, ws_claude_oss):
                            dst_t = dst_root / rel_t
                            if src_t.exists():
                                self.assertEqual(dst_t.read_text(encoding="utf-8"), src_t.read_text(encoding="utf-8"))
                            else:
                                self.assertFalse(dst_t.exists())
                    self.assertEqual(
                        plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                        (),
                    )
