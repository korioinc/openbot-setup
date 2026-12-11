from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .apply import apply_openbot, plan_counts
from .context import current_repository_root, default_openbot_data_dir
from .errors import ApplyCancelled, OpenBotSetupError
from .export import export_openbot
from .formatting import format_openbot
from .planning import plan_openbot
from .rendering import render_plan, should_use_color


def _apply_complete_message(
    added: int,
    changed: int,
    destroyed: int,
    *,
    platform: str | None = None,
) -> str:
    base = (
        "Apply complete! Resources: "
        f"{added} added, {changed} changed, {destroyed} destroyed."
    )
    target_platform = sys.platform if platform is None else platform
    if (added or changed or destroyed) and target_platform.startswith("linux"):
        return (
            f"{base}\n"
            "Start OpenBot on Linux again, for example:\n"
            "  sudo openbot start\n"
            "  sudo systemctl start openbot"
        )
    return base


def _add_common_source_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--openbot-dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="OpenBot data directory (defaults to OPENBOT_DATA_DIR or OS default path)",
    )
    parser.add_argument(
        "--vault-key",
        default=None,
        metavar="KEY",
        help="override keyring password for v10/v11 payloads (defaults to OPENBOT_VAULT_KEY, macOS Keychain, or Linux OpenBot keyring; obk1 uses secret-storage.key)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openbot-setup",
        description="Export, format, plan, and apply declarative OpenBot configurations.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    export_parser = subparsers.add_parser(
        "export",
        help="export OpenBot DB, settings, server preferences, and vault env keys",
        description="Export OpenBot configuration and decrypted vault keys to JSON files.",
    )
    export_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        metavar="DIR",
        help="target directory for exported JSON files (defaults to current working directory)",
    )
    _add_common_source_args(export_parser)

    fmt_parser = subparsers.add_parser(
        "fmt",
        help="canonically format declarative configuration JSON files",
        description="Format local JSON configuration files to match export ordering and layout.",
    )
    fmt_parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="directory containing exported JSON configuration files (defaults to current working directory)",
    )
    fmt_parser.add_argument(
        "-check",
        "--check",
        action="store_true",
        help="check whether configuration files are canonically formatted without modifying them",
    )

    plan_parser = subparsers.add_parser(
        "plan",
        help="preview declarative diff against local OpenBot state",
        description="Read-only preview of local JSON changes against OpenBot state.",
    )
    plan_parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="directory containing exported JSON configuration files (defaults to current working directory)",
    )
    _add_common_source_args(plan_parser)
    plan_parser.add_argument(
        "-no-color",
        "--no-color",
        action="store_true",
        help="disable ANSI colors in plan output",
    )

    apply_parser = subparsers.add_parser(
        "apply",
        help="apply declarative configuration to local OpenBot state",
        description="Preview, approve, and apply declarative JSON configuration to OpenBot.",
    )
    apply_parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="directory containing exported JSON configuration files (defaults to current working directory)",
    )
    _add_common_source_args(apply_parser)
    apply_parser.add_argument(
        "-auto-approve",
        "--auto-approve",
        action="store_true",
        help="skip interactive approval of the displayed plan",
    )
    apply_parser.add_argument(
        "-no-color",
        "--no-color",
        action="store_true",
        help="disable ANSI colors in apply plan output",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "fmt":
            config_dir = args.dir if args.dir is not None else current_repository_root()
            result = format_openbot(config_dir=config_dir, check=args.check)
            if args.check:
                if result.changed:
                    for rel_path in result.changed_files:
                        print(rel_path)
                    print(
                        f"{len(result.changed_files)} file(s) need formatting. "
                        "Run 'openbot-setup fmt' to fix.",
                        file=sys.stderr,
                    )
                    return 3
                print(f"OpenBot config in {result.config_dir} is already formatted.")
                return 0
            if result.changed:
                for rel_path in result.changed_files:
                    print(rel_path)
                print(
                    f"OpenBot config formatted in {result.config_dir} "
                    f"({len(result.changed_files)} updated)."
                )
            else:
                print(f"OpenBot config in {result.config_dir} is already formatted.")
            return 0

        openbot_dir = (
            args.openbot_dir if args.openbot_dir is not None else default_openbot_data_dir()
        )
        vault_key = (
            args.vault_key
            if args.vault_key is not None
            else os.environ.get("OPENBOT_VAULT_KEY")
        )

        if args.command == "export":
            output_dir = args.output if args.output is not None else current_repository_root()
            result = export_openbot(
                output_dir=output_dir,
                openbot_data_dir=openbot_dir,
                vault_key=vault_key,
            )
            for warning in result.warnings:
                print(f"warning: {warning}", file=sys.stderr)
            status = "updated" if result.changed else "already current"
            snap = result.snapshot
            vault = snap.vault
            print(f"OpenBot exported to {result.output_dir} ({status}).")
            print(
                "Resources: "
                f"agents={len(snap.agents)}, "
                f"channels={len(snap.channels)}, "
                f"mcp_servers={len(snap.mcp)}, "
                f"custom_providers={len(snap.settings['customProviders'])}, "
                f"workflows={len(snap.workflows)}, "
                f"cached_skills={len(snap.cached_skills)}, "
                f"vault_logins={len(vault['logins'])}, "
                f"vault_cards={len(vault['cards'])}, "
                f"vault_contact_info={len(vault['contact_info'])}, "
                f"vault_api_keys={len(vault['api_keys'])}."
            )
            return 0

        if args.command == "plan":
            config_dir = args.dir if args.dir is not None else current_repository_root()
            plan = plan_openbot(
                config_dir=config_dir,
                openbot_data_dir=openbot_dir,
                vault_key=vault_key,
            )
            print(
                render_plan(plan, color=should_use_color(args.no_color)),
                end="",
            )
            return 0

        if args.command == "apply":
            config_dir = args.dir if args.dir is not None else current_repository_root()
            plan = apply_openbot(
                config_dir=config_dir,
                openbot_data_dir=openbot_dir,
                vault_key=vault_key,
                auto_approve=args.auto_approve,
                color=should_use_color(args.no_color),
            )
            added, changed, destroyed = plan_counts(plan)
            print(_apply_complete_message(added, changed, destroyed))
            return 0

        parser.error(f"unsupported command: {args.command}")
    except ApplyCancelled as exc:
        print(f"{exc}. No changes were made.", file=sys.stderr)
        return 1
    except OpenBotSetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError) as exc:
        print(f"error: filesystem failure: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    return 0