from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import yaml


def load_fixture(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as fp:
        return yaml.safe_load(fp) or {}


def list_batches(
    fixture: Dict[str, Any],
    extra_batch_ids: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    batches = fixture.get("batches") or []
    if not batches:
        return []

    batch_lookup = {batch.get("batch_id"): batch for batch in batches}
    template = batches[0]
    requested = list(dict.fromkeys(extra_batch_ids or []))
    cloned: List[Dict[str, Any]] = []
    for batch_id in requested:
        if not batch_id or batch_id in batch_lookup:
            continue
        cloned_batch = deepcopy(template)
        cloned_batch["batch_id"] = batch_id
        for team in cloned_batch.get("teams", []) or []:
            team_id = team.get("team_id", "")
            team["topic_name"] = f"{batch_id}-{team_id}"
        cloned.append(cloned_batch)
    return batches + cloned


def iter_workspaces(
    fixture: Dict[str, Any],
    *,
    batch_ids: Optional[Iterable[str]] = None,
    extra_batch_ids: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    if "batches" not in fixture:
        return fixture.get("workspaces", [])

    scenarios = fixture.get("scenarios", {}) or {}
    allowed_batches = set(batch_ids or [])
    workspaces: List[Dict[str, Any]] = []
    for batch in list_batches(fixture, extra_batch_ids):
        batch_id = batch.get("batch_id", "")
        if allowed_batches and batch_id not in allowed_batches:
            continue
        for team in batch.get("teams", []) or []:
            scenario_key = team.get("scenario_key")
            scenario = scenarios.get(scenario_key, {}) or {}
            roles = scenario.get("roles", {}) or {}
            team_id = team.get("team_id", "")
            workspace_key = f"{batch_id}:{team_id}" if batch_id else team_id
            topic_name = team.get("topic_name") or f"{batch_id}-{team_id}"
            members: List[Dict[str, Any]] = []
            for member in team.get("members", []) or []:
                analyst_key = member.get("analyst")
                role_spec = roles.get(analyst_key, {}) or {}
                members.append(
                    {
                        "email": member.get("email", ""),
                        "role": role_spec.get("role", "Analyst"),
                        "avatar": role_spec.get("avatar"),
                        "briefing": role_spec.get("briefing", ""),
                        "job_html": role_spec.get("job_html", ""),
                        "clues_html": role_spec.get("clues_html", ""),
                        "color": role_spec.get("color"),
                        "analyst": analyst_key,
                    }
                )
            workspaces.append(
                {
                    "key": workspace_key,
                    "batch_id": batch_id,
                    "team_id": team_id,
                    "scenario_key": scenario_key,
                    "title": scenario.get("title", team_id),
                    "stream_name": scenario.get("stream_name"),
                    "stream_description": scenario.get("stream_description", ""),
                    "topic_name": topic_name,
                    "summary": scenario.get("summary", ""),
                    "team_briefing_html": scenario.get("team_briefing_html", ""),
                    "panel_title": scenario.get("panel_title", "Briefing & Notes"),
                    "team_tab_label": scenario.get("team_tab_label", "Team briefing"),
                    "clues_tab_label": scenario.get("clues_tab_label", "Your Clues"),
                    "instructions": scenario.get("instructions", []),
                    "ai_panel_title": scenario.get("ai_panel_title", "AI Assistant"),
                    "ai_attitude": team.get("ai_attitude", ""),
                    "members": members,
                }
            )
    return workspaces
