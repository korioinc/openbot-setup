from __future__ import annotations

import io
import json
import os
import random
import stat
import tempfile
import unicodedata
import unittest
from pathlib import Path

from openbot_setup.apply import apply_openbot
from openbot_setup.bindings import load_binding_state
from openbot_setup.constants import (
    OPENBOT_DB_FILENAME,
    SKILL_OWNERSHIP_MARKER,
)
from openbot_setup.errors import ExportError, PlanError
from openbot_setup.export import export_openbot
from openbot_setup.planning import plan_openbot
from openbot_setup.rendering import render_plan
from openbot_setup.safe_storage import encrypt_v10_base64
from openbot_setup.skills import index_shared_skills
from test_export import _seed_full_openbot_dir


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
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            builtin_dir = ws_a / ".agents" / "skills" / "openbot-data"
            builtin_dir.mkdir(parents=True)
            (builtin_dir / SKILL_OWNERSHIP_MARKER).write_text('{"managed":true}\n', encoding="utf-8")
            (builtin_dir / "SKILL.md").write_text("# builtin\n", encoding="utf-8")

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            lib_skill = cfg_dir / "skills" / "category-a" / "shared-tool"
            (lib_skill / "scripts").mkdir(parents=True)
            (lib_skill / "SKILL.md").write_text("# shared-tool v1\n", encoding="utf-8")
            script_path = lib_skill / "scripts" / "check.sh"
            script_path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            if os.name == "posix":
                os.chmod(script_path, 0o755)

            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
            agent_a["skills"].insert(0, "shared-tool")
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
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
            agent_a["skills"] = [".cache/agent-a/skills/sample-skill"]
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
            self.assertTrue((ws_a / ".agents" / "skills" / "sample-skill" / "SKILL.md").is_file())
            self.assertTrue((ws_a / ".agents" / "skills" / "openbot-data" / SKILL_OWNERSHIP_MARKER).is_file())
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )
            _, managed_after = load_binding_state(cfg_dir, data_dir)
            self.assertEqual(managed_after, {})

    def test_missing_local_cache_converges_and_missing_library_or_builtin_collision_fail(self) -> None:
        password = "skills-errors-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            cache_dir = cfg_dir / "skills" / ".cache"
            for p in sorted(cache_dir.rglob("*"), reverse=True):
                p.unlink() if p.is_file() else p.rmdir()
            cache_dir.rmdir()
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
            agent_a["skills"] = ["nonexistent-skill"]
            meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PlanError):
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            ws_a = data_dir / "workspaces" / "agent-a"
            builtin = ws_a / ".agents" / "skills" / "openbot-data"
            builtin.mkdir(parents=True)
            (builtin / SKILL_OWNERSHIP_MARKER).write_text("{}\n", encoding="utf-8")
            (builtin / "SKILL.md").write_text("# builtin\n", encoding="utf-8")
            lib_dup = cfg_dir / "skills" / "category-b" / "openbot-data"
            lib_dup.mkdir(parents=True)
            (lib_dup / "SKILL.md").write_text("# user override\n", encoding="utf-8")
            agent_a["skills"] = ["openbot-data"]
            meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PlanError) as collision_ctx:
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertIn("OpenBot-managed skill", str(collision_ctx.exception))

    def test_cached_skill_removal_deletes_workspace_and_prunes_lockfile(self) -> None:
        password = "cached-remove-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            for slug in ("sample-skill", "legacy-skill", "pack-main", "pack-main-sub"):
                for folder in (".agents/skills", ".claude/skills"):
                    d = ws_a / folder / slug
                    d.mkdir(parents=True, exist_ok=True)
                    (d / "SKILL.md").write_text(f"# {slug}\n", encoding="utf-8")

            for folder in (".agents/skills", ".claude/skills"):
                builtin = ws_a / folder / "openbot-data"
                builtin.mkdir(parents=True, exist_ok=True)
                (builtin / SKILL_OWNERSHIP_MARKER).write_text('{"managed":true}\n', encoding="utf-8")
                (builtin / "SKILL.md").write_text("# builtin\n", encoding="utf-8")

            disabled_legacy = ws_a / ".openbot" / "skills-disabled" / "legacy-skill"
            disabled_legacy.mkdir(parents=True, exist_ok=True)
            (disabled_legacy / "SKILL.md").write_text("# disabled legacy\n", encoding="utf-8")

            lock_file = ws_a / ".openbot" / "skills-lock.json"
            lock_payload = {
                "version": 1,
                "skills": {
                    "id-sample": {"skillId": "id-sample", "slug": "sample-skill"},
                    "id-legacy": {"skillId": "id-legacy", "slug": "legacy-skill"},
                    "id-pack": {
                        "skillId": "id-pack",
                        "slug": "pack-main",
                        "folders": ["pack-main-sub"],
                    },
                },
            }
            lock_file.write_text(json.dumps(lock_payload, indent=2) + "\n", encoding="utf-8")

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            for folder in (".agents/skills", ".claude/skills"):
                (ws_a / folder / "sample-skill" / "SKILL.md").write_text(
                    "# locally customized sample-skill\n",
                    encoding="utf-8",
                )
            self.assertEqual(
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password).operations,
                (),
            )

            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
            agent_a["skills"] = [
                ref
                for ref in agent_a["skills"]
                if ref
                not in {
                    ".cache/agent-a/skills/legacy-skill",
                    ".cache/agent-a/skills/pack-main-sub",
                }
            ]
            meta_file.write_text(json.dumps(agent_a, indent=2) + "\n", encoding="utf-8")

            p1 = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(len(p1.operations), 1)
            rendered = render_plan(p1, color=False)
            self.assertIn('      - skills.legacy-skill: "cached"', rendered)
            self.assertIn('      - skills.pack-main-sub: "cached"', rendered)
            self.assertNotIn("skills.sample-skill", rendered)
            self.assertNotIn("skills.pack-main:", rendered)

            apply_openbot(
                config_dir=cfg_dir,
                openbot_data_dir=data_dir,
                vault_key=password,
                auto_approve=True,
                agents_root=data_dir / "workspaces",
                output_stream=io.StringIO(),
                error_stream=io.StringIO(),
            )

            for folder in (".agents/skills", ".claude/skills"):
                self.assertFalse((ws_a / folder / "legacy-skill").exists())
                self.assertFalse((ws_a / folder / "pack-main-sub").exists())
                self.assertTrue((ws_a / folder / "sample-skill" / "SKILL.md").is_file())
                self.assertTrue((ws_a / folder / "pack-main" / "SKILL.md").is_file())
                self.assertTrue((ws_a / folder / "openbot-data" / SKILL_OWNERSHIP_MARKER).is_file())

            self.assertEqual(
                (ws_a / ".agents" / "skills" / "sample-skill" / "SKILL.md").read_text(encoding="utf-8"),
                "# locally customized sample-skill\n",
            )
            self.assertFalse(disabled_legacy.exists())
            lock_after = json.loads(lock_file.read_text(encoding="utf-8"))
            self.assertEqual(list(lock_after["skills"].keys()), ["id-sample"])

            post = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(post.operations, ())
            self.assertEqual(post.local_fingerprint, post.remote_fingerprint)

    def test_absent_cached_skill_converges_and_invalid_cached_refs_fail(self) -> None:
        password = "cached-validate-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))
            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
            base_agent_a = json.loads(meta_file.read_text(encoding="utf-8"))

            absent_agent = json.loads(json.dumps(base_agent_a))
            absent_agent["skills"].append(".cache/agent-a/skills/not-installed-here")
            meta_file.write_text(json.dumps(absent_agent, indent=2) + "\n", encoding="utf-8")
            p_absent = plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertEqual(p_absent.operations, ())
            self.assertEqual(p_absent.local_fingerprint, p_absent.remote_fingerprint)

            nfd_slug = unicodedata.normalize("NFD", "café")
            bad_refs = [
                ".cache/agent-a/only-three",
                ".cache/agent-a/other/foo",
                ".cache/../skills/foo",
                ".cache/agent-a\\skills\\foo",
                f".cache/agent-a/skills/{nfd_slug}",
            ]
            for bad_ref in bad_refs:
                bad_agent = json.loads(json.dumps(base_agent_a))
                bad_agent["skills"] = [bad_ref]
                meta_file.write_text(json.dumps(bad_agent, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(PlanError, msg=bad_ref):
                    plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            dup_skill = cfg_dir / "skills" / "category-a" / "dup-skill"
            dup_skill.mkdir(parents=True)
            (dup_skill / "SKILL.md").write_text("# dup\n", encoding="utf-8")
            dup_agent = json.loads(json.dumps(base_agent_a))
            dup_agent["skills"] = ["dup-skill", ".cache/agent-a/skills/dup-skill"]
            meta_file.write_text(json.dumps(dup_agent, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PlanError) as dup_ctx:
                plan_openbot(config_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)
            self.assertIn("duplicate skill", str(dup_ctx.exception))

    def test_randomized_skills_property_convergence(self) -> None:
        rng = random.Random(12345)
        password = "prop-skills-pw"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "openbot-data"
            data_dir.mkdir()
            _seed_full_openbot_dir(data_dir, lambda s: encrypt_v10_base64(s, password))

            ws_a = data_dir / "workspaces" / "agent-a"
            claude_sample = ws_a / ".claude" / "skills" / "sample-skill"
            claude_sample.mkdir(parents=True, exist_ok=True)
            (claude_sample / "SKILL.md").write_text("# sample-skill\n", encoding="utf-8")
            for folder in (".agents/skills", ".claude/skills"):
                builtin = ws_a / folder / "openbot-data"
                builtin.mkdir(parents=True, exist_ok=True)
                (builtin / SKILL_OWNERSHIP_MARKER).write_text('{"managed":true}\n', encoding="utf-8")
                (builtin / "SKILL.md").write_text("# builtin\n", encoding="utf-8")

            cfg_dir = root / "repo-cfg"
            cfg_dir.mkdir()
            export_openbot(output_dir=cfg_dir, openbot_data_dir=data_dir, vault_key=password)

            shared_pool = ("shared-alpha", "shared-beta")
            cached_pool = ("sample-skill", "cached-gamma", "cached-delta")
            absent_ref = ".cache/agent-a/skills/remote-only"

            for slug in shared_pool:
                sdir = cfg_dir / "skills" / "core" / slug
                sdir.mkdir(parents=True, exist_ok=True)
                (sdir / "SKILL.md").write_text(f"# {slug} init\n", encoding="utf-8")

            for step in range(12):
                for slug in shared_pool:
                    sdir = cfg_dir / "skills" / "core" / slug
                    if rng.random() < 0.4:
                        (sdir / "SKILL.md").write_text(f"# {slug} step {step}\n", encoding="utf-8")

                installed_cached: dict[str, str] = {}
                lock_skills: dict[str, dict[str, str]] = {}
                for c_slug in cached_pool:
                    target_a = ws_a / ".agents" / "skills" / c_slug
                    target_c = ws_a / ".claude" / "skills" / c_slug
                    if rng.random() < 0.6 or target_a.exists():
                        if not target_a.exists():
                            content = f"# {c_slug} local step {step}\n"
                            for tdir in (target_a, target_c):
                                tdir.mkdir(parents=True, exist_ok=True)
                                (tdir / "SKILL.md").write_text(content, encoding="utf-8")
                        elif rng.random() < 0.4:
                            edited = f"# {c_slug} custom step {step}\n"
                            for tdir in (target_a, target_c):
                                tdir.mkdir(parents=True, exist_ok=True)
                                (tdir / "SKILL.md").write_text(edited, encoding="utf-8")
                        installed_cached[c_slug] = (target_a / "SKILL.md").read_text(encoding="utf-8")
                        lock_skills[f"lock-{c_slug}"] = {"skillId": f"lock-{c_slug}", "slug": c_slug}
                        if rng.random() < 0.3:
                            ddir = ws_a / ".openbot" / "skills-disabled" / c_slug
                            ddir.mkdir(parents=True, exist_ok=True)
                            (ddir / "SKILL.md").write_text("# disabled copy\n", encoding="utf-8")

                meta_dir = ws_a / ".openbot"
                meta_dir.mkdir(parents=True, exist_ok=True)
                (meta_dir / "skills-lock.json").write_text(
                    json.dumps({"version": 1, "skills": lock_skills}, indent=2) + "\n",
                    encoding="utf-8",
                )

                desired_shared = sorted(s for s in shared_pool if rng.random() < 0.5)
                kept_cached = sorted(c for c in installed_cached if rng.random() < 0.6)
                refs = [*desired_shared, *[f".cache/agent-a/skills/{c}" for c in kept_cached]]
                if rng.random() < 0.5:
                    refs.append(absent_ref)
                rng.shuffle(refs)

                meta_file = cfg_dir / "agents" / "agent-a" / "metadata.json"
                agent_a = json.loads(meta_file.read_text(encoding="utf-8"))
                agent_a["skills"] = refs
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

                for folder in (".agents/skills", ".claude/skills"):
                    self.assertTrue((ws_a / folder / "openbot-data" / SKILL_OWNERSHIP_MARKER).is_file())
                    for s_slug in desired_shared:
                        expected_md = (cfg_dir / "skills" / "core" / s_slug / "SKILL.md").read_text(
                            encoding="utf-8"
                        )
                        self.assertEqual(
                            (ws_a / folder / s_slug / "SKILL.md").read_text(encoding="utf-8"),
                            expected_md,
                        )
                    for c_slug in kept_cached:
                        self.assertEqual(
                            (ws_a / folder / c_slug / "SKILL.md").read_text(encoding="utf-8"),
                            installed_cached[c_slug],
                        )
                    for dropped in set(shared_pool) - set(desired_shared):
                        self.assertFalse((ws_a / folder / dropped).exists())
                    for dropped_c in set(cached_pool) - set(kept_cached):
                        self.assertFalse((ws_a / folder / dropped_c).exists())

                lock_after = json.loads((meta_dir / "skills-lock.json").read_text(encoding="utf-8"))
                lock_slugs_after = {entry["slug"] for entry in lock_after["skills"].values()}
                self.assertEqual(lock_slugs_after, set(kept_cached))
                for dropped_c in set(cached_pool) - set(kept_cached):
                    self.assertFalse((meta_dir / "skills-disabled" / dropped_c).exists())
                for c_slug in list(ws_a.joinpath(".agents/skills").iterdir()):
                    if c_slug.name in set(cached_pool) - set(kept_cached):
                        self.fail(f"unexpected leftover cached dir {c_slug}")
