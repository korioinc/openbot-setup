from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from openbot_setup.bindings import binding_path, load_bindings, write_bindings
from openbot_setup.domain import ResourceBinding
from openbot_setup.errors import ExportError


class BindingsTests(unittest.TestCase):
    def test_missing_binding_cache_returns_empty_and_write_creates_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / "config"
            config_dir.mkdir()
            openbot_dir = root / "openbot"
            openbot_dir.mkdir()

            self.assertEqual(load_bindings(config_dir, openbot_dir), ())

            bindings = (
                ResourceBinding("agent", "SAMPLE_AGENT", "agent-123", "Sample Agent"),
                ResourceBinding("channel", "ch-1", "ch-1", "general"),
                ResourceBinding("mcp", "sample-mcp", "mcp-1", "sample-mcp"),
                ResourceBinding("workflow", "Sample", "wf-1", "Sample"),
            )
            write_bindings(config_dir, openbot_dir, bindings)

            target = binding_path(config_dir)
            self.assertTrue(target.is_file())
            if os.name == "posix":
                mode = stat.S_IMODE(target.stat().st_mode)
                self.assertEqual(mode, 0o600)

            loaded = load_bindings(config_dir, openbot_dir)
            self.assertEqual(loaded, bindings)

    def test_rejects_mismatched_openbot_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / "config"
            config_dir.mkdir()
            dir_a = root / "openbot-a"
            dir_b = root / "openbot-b"
            dir_a.mkdir()
            dir_b.mkdir()

            write_bindings(
                config_dir,
                dir_a,
                (ResourceBinding("agent", "AGENT_A", "agent-a", "Agent A"),),
            )
            with self.assertRaises(ExportError) as ctx:
                load_bindings(config_dir, dir_b)
            self.assertIn("belongs to OpenBot directory", str(ctx.exception))

    def test_rejects_duplicate_remote_id_casefold_collision_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / "config"
            config_dir.mkdir()
            openbot_dir = root / "openbot"
            openbot_dir.mkdir()

            with self.assertRaises(ExportError):
                write_bindings(
                    config_dir,
                    openbot_dir,
                    (
                        ResourceBinding("agent", "A", "same-id", "A"),
                        ResourceBinding("agent", "B", "same-id", "B"),
                    ),
                )

            with self.assertRaises(ExportError):
                write_bindings(
                    config_dir,
                    openbot_dir,
                    (
                        ResourceBinding("mcp", "SampleTool", "mcp-1", "SampleTool"),
                        ResourceBinding("mcp", "sampletool", "mcp-2", "sampletool"),
                    ),
                )

            cache_dir = config_dir / ".cache"
            cache_dir.mkdir(exist_ok=True)
            outside = root / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            (cache_dir / "bindings.json").symlink_to(outside)
            with self.assertRaises(ExportError):
                load_bindings(config_dir, openbot_dir)

            payload_file = root / "corrupt.json"
            (cache_dir / "bindings.json").unlink()
            (cache_dir / "bindings.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "openbot_dir": openbot_dir.resolve().as_posix(),
                        "resources": {
                            "agent": {
                                "A": {"remote_id": "id-1", "last_known_name": "A"},
                                "a": {"remote_id": "id-2", "last_known_name": "a"},
                            },
                            "channel": {},
                            "mcp": {},
                            "workflow": {},
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ExportError):
                load_bindings(config_dir, openbot_dir)
            payload_file.unlink(missing_ok=True)