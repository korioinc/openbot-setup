from __future__ import annotations

import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, TextIO

from .bindings import binding_path, load_binding_cache, render_bindings_bytes, write_bindings
from .constants import OPENBOT_DB_FILENAME
from .context import current_repository_root, default_agents_root, default_openbot_data_dir
from .domain import DesiredState, Plan, ResourceBinding, WebhookRoutineBinding
from .errors import ApplyCancelled, ApplyError
from .filesystem import is_regular_file, resolve_target_ownership
from .instructions import sync_agent_workspace_instructions
from .local_state import load_desired_state
from .openbot_db import read_database_snapshot
from .openbot_db_writer import apply_database_changes, check_openbot_not_running
from .openbot_files_writer import apply_files_changes
from .planning import plan_openbot
from .rendering import render_plan
from .safe_storage import SafeStorageResolver
from .skill_ignore import SkillIgnoreMatcher
from .skills import index_shared_skills, sync_agent_workspace_skills


def _contains_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_contains_nul(k) or _contains_nul(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_nul(item) for item in value)
    if hasattr(value, "__dataclass_fields__"):
        return _contains_nul(asdict(value))
    return False


def _validate_apply_plan(plan: Plan) -> None:
    prev_phase = -1
    pruning = False
    for op in plan.operations:
        if _contains_nul(op.name) or _contains_nul(op.desired):
            raise ApplyError(
                f"apply cannot execute {op.resource_type}/{op.key}: text contains NUL byte"
            )
        if op.phase < prev_phase:
            raise ApplyError(
                f"apply cannot execute out-of-order operation: {op.resource_type}/{op.key}"
            )
        prev_phase = op.phase
        if op.action == "delete":
            pruning = True
            if not op.destructive or op.phase < 70:
                raise ApplyError(
                    f"apply delete operation has invalid phase: {op.resource_type}/{op.key}"
                )
        elif pruning:
            raise ApplyError("apply plan places upsert after destructive deletion")
        if op.action == "create" and op.remote_id is not None:
            raise ApplyError(f"create operation unexpectedly has id: {op.resource_type}/{op.key}")
        if op.action != "create" and op.remote_id is None:
            raise ApplyError(f"update/delete operation missing id: {op.resource_type}/{op.key}")


def _approve_apply(
    auto_approve: bool,
    *,
    input_stream: TextIO,
    error_stream: TextIO,
) -> None:
    if auto_approve:
        return
    error_stream.write(
        "\nDo you want to perform these actions?\n"
        "  OpenBot Setup will apply the changes shown above.\n"
        "  Only 'yes' will be accepted to approve.\n\n"
        "  Enter a value: "
    )
    error_stream.flush()
    response = input_stream.readline()
    if response == "" or response.strip() != "yes":
        raise ApplyCancelled("apply cancelled")


def _write_bindings_if_needed(
    config_dir: Path,
    openbot_data_dir: Path,
    bindings: tuple[ResourceBinding, ...],
    *,
    managed_skills: dict[str, Sequence[str]] | None = None,
    webhook_routines: Sequence[WebhookRoutineBinding] = (),
) -> None:
    target = binding_path(config_dir)
    expected = render_bindings_bytes(
        openbot_data_dir,
        bindings,
        managed_skills=managed_skills,
        webhook_routines=webhook_routines,
    )
    if is_regular_file(target):
        try:
            if target.read_bytes() == expected:
                return
        except OSError:
            pass
    write_bindings(
        config_dir,
        openbot_data_dir,
        bindings,
        managed_skills=managed_skills,
        webhook_routines=webhook_routines,
    )


def _build_applied_bindings(
    desired: DesiredState,
    agent_ids: dict[str, str],
    channel_ids: dict[str, str],
    mcp_ids: dict[str, str],
    workflow_ids: dict[str, str],
) -> tuple[ResourceBinding, ...]:
    bindings: list[ResourceBinding] = []
    for agent in desired.agents:
        key = str(agent["key"])
        bindings.append(
            ResourceBinding(
                resource_type="agent",
                key=key,
                remote_id=agent_ids[key],
                last_known_name=unicodedata.normalize("NFC", str(agent.get("name", ""))),
            )
        )
    for channel in desired.channels:
        key = str(channel["key"])
        bindings.append(
            ResourceBinding(
                resource_type="channel",
                key=key,
                remote_id=channel_ids[key],
                last_known_name=unicodedata.normalize("NFC", str(channel.get("name", ""))),
            )
        )
    for server in desired.mcp:
        name = unicodedata.normalize("NFC", str(server["name"]))
        bindings.append(
            ResourceBinding(
                resource_type="mcp",
                key=name,
                remote_id=mcp_ids[name],
                last_known_name=name,
            )
        )
    for wf in desired.workflows:
        title = unicodedata.normalize("NFC", str(wf["title"]))
        bindings.append(
            ResourceBinding(
                resource_type="workflow",
                key=title,
                remote_id=workflow_ids[title],
                last_known_name=title,
            )
        )
    return tuple(sorted(bindings, key=lambda b: (b.resource_type, b.key)))


def plan_counts(plan: Plan) -> tuple[int, int, int]:
    added = sum(1 for op in plan.operations if op.action == "create")
    changed = sum(1 for op in plan.operations if op.action == "update")
    destroyed = sum(1 for op in plan.operations if op.action == "delete")
    return added, changed, destroyed


def apply_openbot(
    *,
    config_dir: Path | None = None,
    openbot_data_dir: Path | None = None,
    vault_key: str | None = None,
    auto_approve: bool = False,
    color: bool = False,
    agents_root: Path | None = None,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
    error_stream: TextIO | None = None,
) -> Plan:
    resolved_config = (config_dir or current_repository_root()).resolve()
    resolved_data_dir = (openbot_data_dir or default_openbot_data_dir()).expanduser().resolve()
    out = output_stream if output_stream is not None else sys.stdout
    err = error_stream if error_stream is not None else sys.stderr
    inp = input_stream if input_stream is not None else sys.stdin

    plan = plan_openbot(
        config_dir=resolved_config,
        openbot_data_dir=resolved_data_dir,
        vault_key=vault_key,
    )
    out.write(render_plan(plan, color=color))
    out.flush()
    _validate_apply_plan(plan)

    if not plan.operations:
        _write_bindings_if_needed(
            resolved_config,
            resolved_data_dir,
            plan.bindings,
            managed_skills=dict(plan.managed_skills),
            webhook_routines=plan.webhook_routine_bindings,
        )
        return plan

    check_openbot_not_running(resolved_data_dir)
    _approve_apply(auto_approve, input_stream=inp, error_stream=err)

    approved_plan = plan_openbot(
        config_dir=resolved_config,
        openbot_data_dir=resolved_data_dir,
        vault_key=vault_key,
    )
    if approved_plan != plan:
        raise ApplyError(
            "apply aborted before mutation because local configuration or OpenBot "
            "state changed after plan approval; review a new plan"
        )
    check_openbot_not_running(resolved_data_dir)

    binding_cache = load_binding_cache(resolved_config, resolved_data_dir)
    prev_managed_skills = binding_cache.managed_skills
    desired = load_desired_state(resolved_config)
    ignore_matcher = SkillIgnoreMatcher.from_config_dir(resolved_config)
    shared_skills = index_shared_skills(resolved_config, ignore_matcher=ignore_matcher)
    target_owner = resolve_target_ownership(resolved_data_dir)
    effective_agents_root = (
        agents_root if agents_root is not None else default_agents_root(resolved_data_dir)
    )
    storage = SafeStorageResolver(
        vault_key,
        data_dir=resolved_data_dir,
        file_owner=target_owner,
    )
    agent_ids, channel_ids, mcp_ids, workflow_ids, applied_webhook_bindings = apply_database_changes(
        resolved_data_dir / OPENBOT_DB_FILENAME,
        desired,
        plan,
        agents_root=effective_agents_root,
        owner=target_owner,
        storage=storage,
        cached_webhook_bindings=binding_cache.webhook_routines,
    )
    apply_files_changes(
        resolved_data_dir,
        desired,
        agent_ids,
        channel_ids,
        mcp_ids,
        storage,
        owner=target_owner,
    )

    db_after = read_database_snapshot(resolved_data_dir / OPENBOT_DB_FILENAME)
    workspace_by_id = {
        str(agent["id"]): Path(str(agent["workspacePath"]))
        for agent in db_after.agents
        if isinstance(agent.get("workspacePath"), str) and agent["workspacePath"]
    }
    desired_instructions = dict(desired.agent_instructions)
    for agent in desired.agents:
        agent_key = str(agent["key"])
        agent_id = agent_ids[agent_key]
        workspace_path = workspace_by_id.get(agent_id)
        if workspace_path is None:
            continue
        desired_managed = {
            str(ref): shared_skills[str(ref)]
            for ref in agent.get("skills", [])
            if isinstance(ref, str)
        }
        sync_agent_workspace_skills(
            workspace_path,
            desired_managed,
            set(prev_managed_skills.get(agent_key, ())),
            owner=target_owner,
            ignore_matcher=ignore_matcher,
        )
        sync_agent_workspace_instructions(
            workspace_path,
            desired_instructions.get(agent_key),
            owner=target_owner,
        )

    applied_bindings = _build_applied_bindings(
        desired,
        agent_ids,
        channel_ids,
        mcp_ids,
        workflow_ids,
    )
    postflight = plan_openbot(
        config_dir=resolved_config,
        openbot_data_dir=resolved_data_dir,
        vault_key=vault_key,
        bindings_override=applied_bindings,
        managed_skills_override=dict(plan.managed_skills),
        webhook_routine_bindings_override=applied_webhook_bindings,
    )
    if postflight.operations:
        details = ", ".join(
            f"{op.resource_type}/{op.key} ({op.action})"
            for op in postflight.operations
        )
        raise ApplyError(
            f"apply completed mutations, but postflight found remaining diff: {details}"
        )

    write_bindings(
        resolved_config,
        resolved_data_dir,
        postflight.bindings,
        managed_skills=dict(postflight.managed_skills),
        webhook_routines=postflight.webhook_routine_bindings,
    )
    return plan