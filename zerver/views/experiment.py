import json
import re
import socket
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from pathlib import Path
from typing import Any, Dict, List, Optional

import urllib.error
import urllib.request

from django.conf import settings
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from zerver.lib.experiment_config import iter_workspaces, list_batches, load_fixture
from zerver.lib.response import json_response, json_success
from zerver.lib.exceptions import JsonableError
from zerver.models import (
    ExperimentAIConversation,
    ExperimentScratchpad,
    ExperimentSubmission,
    ExperimentSubmissionEvent,
    ExperimentTeamSubmission,
    ExperimentTeamReaction,
    ExperimentTeamReply,
    Message,
    Recipient,
    Stream,
    UserProfile,
)
from zerver.models.users import UserProfile
from zerver.models.clients import get_client
from zerver.actions.message_send import check_send_stream_message_by_id

ADMIN_EXIT_CODE = "1234"
BATCH_SESSION_KEY = "experiment_batch_id"
SURVEY_COMPLETED_SESSION_PREFIX = "experiment_survey_completed"
SURVEY_PENDING_SESSION_KEY = "experiment_survey_pending"
QUALTRICS_SURVEY_URL = "https://usu.co1.qualtrics.com/jfe/form/SV_envjLTPmGX4MHBk"
PRE_SURVEY_STAGE = "pre"
POST_SURVEY_STAGE = "post"
SURVEY_WORKSPACE_KEY_PREFIX = "survey"

FIXTURE_PATH = Path(settings.DEPLOY_ROOT) / "tools" / "experiment_fixture.yaml"
BATCHES_PATH = Path(settings.DEPLOY_ROOT) / "var" / "experiment_batches.json"
TEAM_HISTORY_LIMIT = 40
TEAM_TYPING_TTL_SECONDS = 7
TEAM_TYPING_STALE_SECONDS = 6
SUBMISSION_MAX_CHOICE_LEN = 20


def _load_fixture() -> Dict[str, Any]:
    return load_fixture(FIXTURE_PATH)


def get_experiment_users() -> List[Dict[str, str]]:
    fixture = _load_fixture()
    return [
        {"full_name": user["full_name"], "email": user["email"]}
        for user in fixture.get("users", [])
    ]


def _participant_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "participant"


def _participant_map() -> Dict[str, Dict[str, str]]:
    mapping: Dict[str, Dict[str, str]] = {}
    for user in get_experiment_users():
        slug = _participant_slug(user.get("full_name", ""))
        if slug in mapping:
            continue
        mapping[slug] = user
    return mapping


def _qualtrics_survey_url_for_participant(
    *, batch_id: str, participant_slug: str, participant_name: str, survey_stage: str
) -> str:
    parts = urlsplit(QUALTRICS_SURVEY_URL)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(
        {
            "batch_id": batch_id,
            "participant_slug": participant_slug,
            "participant_name": participant_name,
            "survey_stage": survey_stage,
        }
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _participant_slug_for_email(email: str) -> Optional[str]:
    normalized = email.lower()
    for slug, user in _participant_map().items():
        if user.get("email", "").lower() == normalized:
            return slug
    return None


def _survey_completed_session_key(batch_id: str, participant_slug: str, stage: str) -> str:
    return f"{SURVEY_COMPLETED_SESSION_PREFIX}_{stage}_{batch_id}_{participant_slug}"


def _legacy_pre_survey_key(batch_id: str, participant_slug: str) -> str:
    return f"{SURVEY_COMPLETED_SESSION_PREFIX}_{batch_id}_{participant_slug}"


def _survey_workspace_key(batch_id: str) -> str:
    return f"{SURVEY_WORKSPACE_KEY_PREFIX}:{batch_id}"


def _is_survey_completed(
    request: HttpRequest,
    *,
    user: UserProfile,
    batch_id: str,
    participant_slug: str,
    stage: str,
) -> bool:
    if request.session.get(_survey_completed_session_key(batch_id, participant_slug, stage)):
        return True
    if stage == PRE_SURVEY_STAGE and request.session.get(
        _legacy_pre_survey_key(batch_id, participant_slug)
    ):
        return True
    event_type = f"survey_{stage}_complete"
    if ExperimentSubmissionEvent.objects.filter(
        user=user,
        workspace_key=_survey_workspace_key(batch_id),
        event_type=event_type,
        payload__participant_slug=participant_slug,
    ).exists():
        return True
    return False


def _mark_survey_completed(
    request: HttpRequest,
    *,
    user: UserProfile,
    batch_id: str,
    participant_slug: str,
    stage: str,
) -> None:
    request.session[_survey_completed_session_key(batch_id, participant_slug, stage)] = True
    if stage == PRE_SURVEY_STAGE:
        request.session[_legacy_pre_survey_key(batch_id, participant_slug)] = True
    event_type = f"survey_{stage}_complete"
    ExperimentSubmissionEvent.objects.get_or_create(
        user=user,
        workspace_key=_survey_workspace_key(batch_id),
        event_type=event_type,
        payload={"participant_slug": participant_slug, "batch_id": batch_id, "stage": stage},
    )


def _user_workspace_keys_for_batch(
    fixture: Dict[str, Any], *, batch_id: str, user_email: str
) -> List[str]:
    keys: List[str] = []
    normalized = user_email.lower()
    for workspace in iter_workspaces(
        fixture, batch_ids=[batch_id], extra_batch_ids=_load_extra_batches()
    ):
        members = workspace.get("members", [])
        if any((member.get("email") or "").lower() == normalized for member in members):
            workspace_key = workspace.get("key")
            if workspace_key:
                keys.append(workspace_key)
    return keys


def _all_user_workspaces_team_submitted(
    fixture: Dict[str, Any], *, batch_id: str, user_email: str
) -> bool:
    normalized_user_email = user_email.lower()
    user_workspace_specs: List[Dict[str, Any]] = []
    all_member_emails: set[str] = set()

    for workspace in iter_workspaces(
        fixture, batch_ids=[batch_id], extra_batch_ids=_load_extra_batches()
    ):
        members = workspace.get("members", [])
        member_emails = [
            (member.get("email") or "").lower() for member in members if member.get("email")
        ]
        if normalized_user_email in member_emails:
            user_workspace_specs.append(workspace)
            all_member_emails.update(member_emails)

    if not user_workspace_specs:
        return False

    profiles = {
        profile.delivery_email.lower(): profile
        for profile in UserProfile.objects.filter(delivery_email__in=all_member_emails)
    }
    profile_ids = [profile.id for profile in profiles.values()]
    if not profile_ids:
        return False

    submissions = {
        (submission.workspace_key, submission.user_id): submission
        for submission in ExperimentSubmission.objects.filter(
            workspace_key__in=[ws.get("key") for ws in user_workspace_specs],
            user_id__in=profile_ids,
        )
    }

    for workspace in user_workspace_specs:
        members = workspace.get("members", [])
        for member in members:
            email = (member.get("email") or "").lower()
            profile = profiles.get(email)
            if not profile:
                return False
            submission = submissions.get((workspace.get("key"), profile.id))
            if not submission or not submission.individual_submitted_at:
                return False

    return True


def _render_experiment_complete_page(
    request: HttpRequest, *, batch_id: str
) -> HttpResponse:
    return render(
        request,
        "zerver/experiment_post_survey_complete.html",
        {
            "current_user_name": request.user.full_name,
            "batch_id": batch_id,
        },
    )


def _load_extra_batches() -> List[str]:
    if not BATCHES_PATH.exists():
        return []
    try:
        data = json.loads(BATCHES_PATH.read_text())
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = data.get("batch_ids", [])
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if item]


def _save_extra_batches(batch_ids: List[str]) -> None:
    BATCHES_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"batch_ids": list(dict.fromkeys(batch_ids))}
    BATCHES_PATH.write_text(json.dumps(payload, indent=2))


def _all_batches(fixture: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list_batches(fixture, _load_extra_batches())


def _available_batch_ids(fixture: Dict[str, Any]) -> List[str]:
    return [batch.get("batch_id") for batch in _all_batches(fixture) if batch.get("batch_id")]


def _selected_batch_id(request: HttpRequest, fixture: Dict[str, Any]) -> Optional[str]:
    batch_id = request.session.get(BATCH_SESSION_KEY)
    available = _available_batch_ids(fixture)
    if batch_id in available:
        return batch_id
    if len(available) == 1:
        request.session[BATCH_SESSION_KEY] = available[0]
        return available[0]
    return None


def _workspace_keys_for_batch(fixture: Dict[str, Any], batch_id: str) -> set[str]:
    return {
        workspace["key"]
        for workspace in iter_workspaces(
            fixture, batch_ids=[batch_id], extra_batch_ids=_load_extra_batches()
        )
    }


def _fixture_user_lookup() -> Dict[str, str]:
    fixture = _load_fixture()
    return {
        user.get("email", "").lower(): user.get("full_name", user.get("email", "Participant"))
        for user in fixture.get("users", [])
    }


def _workspace_palette(index: int) -> tuple[str, str]:
    colors = ["#4f46e5", "#0ea5e9", "#ea580c", "#f97316", "#16a34a", "#0284c7"]
    icons = ["●", "◆", "■", "★", "▲", "○"]
    return colors[index % len(colors)], icons[index % len(icons)]


def _cache_bust_static(path: Optional[str]) -> Optional[str]:
    if not path or "?" in path or not path.startswith("/static/"):
        return path
    static_path = Path(settings.DEPLOY_ROOT) / path.lstrip("/")
    if not static_path.exists():
        return path
    version = int(static_path.stat().st_mtime)
    return f"{path}?v={version}"


def _workspace_stream_name(workspace: Dict[str, Any]) -> Optional[str]:
    return workspace.get("stream_name") or workspace.get("channel_name")


def _get_workspace_spec(workspace_key: str) -> Optional[Dict[str, Any]]:
    fixture = _load_fixture()
    for workspace in iter_workspaces(fixture, extra_batch_ids=_load_extra_batches()):
        if workspace.get("key") == workspace_key:
            return workspace
    return None


def _scenario_config(fixture: Dict[str, Any], workspace_spec: Dict[str, Any]) -> Dict[str, Any]:
    scenario_key = workspace_spec.get("scenario_key")
    return (fixture.get("scenarios") or {}).get(scenario_key, {}) or {}


def _analyst_order_for_workspace(fixture: Dict[str, Any], workspace_spec: Dict[str, Any]) -> List[str]:
    scenario = _scenario_config(fixture, workspace_spec)
    roles = scenario.get("roles") or {}
    return list(roles.keys())


def _answer_choices_for_analyst(analyst_key: Optional[str]) -> List[str]:
    if analyst_key in {"A", "B", "C"}:
        if analyst_key == "C":
            return ["A", "B", "C", "D", "E", "F"]
        return ["A", "B", "C", "D", "E", "F"]
    if analyst_key in {"D", "E", "F"}:
        return ["A", "B", "C", "D", "E", "F"]
    return []


def _submission_state_for_workspace(
    fixture: Dict[str, Any],
    workspace_spec: Dict[str, Any],
    user_lookup: Dict[str, str],
) -> Dict[str, Any]:
    members = workspace_spec.get("members", [])
    emails = [member.get("email", "").lower() for member in members if member.get("email")]
    profiles = {
        profile.delivery_email.lower(): profile
        for profile in UserProfile.objects.filter(delivery_email__in=emails)
    }
    submissions = {
        submission.user_id: submission
        for submission in ExperimentSubmission.objects.filter(
            user_id__in=[profile.id for profile in profiles.values()],
            workspace_key=workspace_spec.get("key"),
        )
    }
    team_submission = ExperimentTeamSubmission.objects.filter(
        workspace_key=workspace_spec.get("key")
    ).first()

    member_status: List[Dict[str, Any]] = []
    ready_flags: List[bool] = []
    for member in members:
        email = member.get("email", "").lower()
        profile = profiles.get(email)
        submission = submissions.get(profile.id) if profile else None
        member_status.append(
            {
                "name": user_lookup.get(email, member.get("full_name", email or "Participant")),
                "email": email,
                "analyst": member.get("analyst"),
                "submitted": bool(submission and submission.individual_submitted_at),
                "submitted_at": submission.individual_submitted_at.isoformat()
                if submission and submission.individual_submitted_at
                else None,
                "team_ready": bool(submission and submission.team_ready),
                "team_ready_at": submission.team_ready_at.isoformat()
                if submission and submission.team_ready_at
                else None,
            }
        )
        ready_flags.append(bool(submission and submission.team_ready))

    return {
        "members": member_status,
        "team": {
            "submitted": bool(team_submission),
            "submitted_at": team_submission.submitted_at.isoformat()
            if team_submission
            else None,
            "answer": team_submission.team_answer if team_submission else "",
            "all_ready": bool(member_status) and all(ready_flags),
        },
    }


def _stream_for_workspace(user: UserProfile, workspace: Dict[str, Any]) -> Optional[Stream]:
    stream_name = _workspace_stream_name(workspace)
    if not stream_name:
        return None
    try:
        return Stream.objects.get(realm=user.realm, name__iexact=stream_name)
    except Stream.DoesNotExist:
        return None


def _recipient_for_stream(stream: Stream) -> Optional[Recipient]:
    try:
        return Recipient.objects.get(type=Recipient.STREAM, type_id=stream.id)
    except Recipient.DoesNotExist:
        return None


def _role_color_for_member(member: Dict[str, Any], roles_payload: List[Dict[str, str]]) -> Optional[str]:
    member_name = member.get("name") or member.get("email")
    for role in roles_payload:
        if role.get("name") == member_name:
            return role.get("color")
    return None


def _serialize_team_message(message: Message, color: Optional[str] = None) -> Dict[str, str]:
    timestamp = timezone.localtime(message.date_sent)
    return {
        "id": message.id,
        "author": message.sender.full_name,
        "time": timestamp.strftime("%-I:%M %p").lstrip("0"),
        "body": message.content,
        "color": color,
    }


def _reaction_payload(reactions: List[ExperimentTeamReaction]) -> Dict[int, List[Dict[str, Any]]]:
    by_message: Dict[int, Dict[str, List[str]]] = {}
    for reaction in reactions:
        message_reactions = by_message.setdefault(reaction.message_id, {})
        users = message_reactions.setdefault(reaction.emoji, [])
        users.append(reaction.user.full_name)

    payload: Dict[int, List[Dict[str, Any]]] = {}
    for message_id, emoji_map in by_message.items():
        entries = []
        for emoji, users in emoji_map.items():
            entries.append({"emoji": emoji, "count": len(users), "users": users})
        payload[message_id] = entries
    return payload


def _reply_payload(
    replies: List[ExperimentTeamReply],
    parent_messages: Dict[int, Message],
) -> Dict[int, Dict[str, Any]]:
    payload: Dict[int, Dict[str, Any]] = {}
    for reply in replies:
        parent = parent_messages.get(reply.parent_message_id)
        if not parent:
            continue
        payload[reply.message_id] = {
            "id": parent.id,
            "author": parent.sender.full_name,
            "time": timezone.localtime(parent.date_sent).strftime("%-I:%M %p").lstrip("0"),
            "body": parent.content,
        }
    return payload


def _load_team_history(
    user: UserProfile,
    workspace: Dict[str, Any],
    stream: Optional[Stream] = None,
    roles_payload: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, str]]:
    if stream is None:
        stream = _stream_for_workspace(user, workspace)
    topic_name = workspace.get("topic_name")
    if not stream or not topic_name:
        return []

    recipient = _recipient_for_stream(stream)
    if recipient is None:
        return []

    qs = (
        Message.objects.filter(recipient=recipient, subject__iexact=topic_name)
        .select_related("sender")
        .order_by("-id")[:TEAM_HISTORY_LIMIT]
    )
    color_lookup: Dict[str, Optional[str]] = {}
    if roles_payload:
        for role in roles_payload:
            if role.get("name"):
                color_lookup[role["name"]] = role.get("color")
            if role.get("email"):
                color_lookup[role["email"]] = role.get("color")
    messages_list = list(qs)[::-1]
    message_ids = [message.id for message in messages_list]
    reactions_map: Dict[int, List[Dict[str, Any]]] = {}
    replies_map: Dict[int, Dict[str, Any]] = {}
    if message_ids:
        reactions_qs = (
            ExperimentTeamReaction.objects.filter(
                workspace_key=workspace.get("key", ""), message_id__in=message_ids
            )
            .select_related("user")
            .order_by("created_at", "id")
        )
        reactions_map = _reaction_payload(list(reactions_qs))

        replies_qs = (
            ExperimentTeamReply.objects.filter(
                workspace_key=workspace.get("key", ""), message_id__in=message_ids
            )
            .select_related("user")
            .order_by("created_at", "id")
        )
        parent_ids = {reply.parent_message_id for reply in replies_qs}
        parents = (
            Message.objects.filter(id__in=parent_ids)
            .select_related("sender")
            .only("id", "content", "date_sent", "sender__full_name")
        )
        parent_map = {parent.id: parent for parent in parents}
        replies_map = _reply_payload(list(replies_qs), parent_map)

    serialized: List[Dict[str, Any]] = []
    for message in messages_list:
        author = message.sender.full_name
        base_color = color_lookup.get(author)
        if not base_color:
            base_color = color_lookup.get(message.sender.delivery_email.lower())
        payload = _serialize_team_message(message, base_color)
        if message.id in reactions_map:
            payload["reactions"] = reactions_map[message.id]
        if message.id in replies_map:
            payload["reply_to"] = replies_map[message.id]
        serialized.append(payload)
    return serialized


def get_user_workspaces(user: UserProfile, *, batch_id: str) -> List[Dict[str, Any]]:
    fixture = _load_fixture()
    user_email = user.delivery_email.lower()
    user_lookup = _fixture_user_lookup()
    histories = {
        convo.workspace_key: convo.history
        for convo in ExperimentAIConversation.objects.filter(user=user)
    }
    user_workspaces: List[Dict[str, Any]] = []

    for workspace in iter_workspaces(
        fixture, batch_ids=[batch_id], extra_batch_ids=_load_extra_batches()
    ):
        members = workspace.get("members", [])
        assigned_member = None
        roles_payload = []
        for idx, member in enumerate(members):
            color, icon = _workspace_palette(idx)
            member_email = member.get("email", "")
            color = member.get("color") or color
            display_name = user_lookup.get(
                member_email.lower(), member.get("full_name", member_email or "Participant")
            )
            roles_payload.append(
                {
                    "name": display_name,
                    "role": member.get("role", "Analyst"),
                    "color": color,
                    "icon": icon,
                    "email": member_email.lower(),
                    "avatar": _cache_bust_static(member.get("avatar")),
                }
            )
            if member_email.lower() == user_email:
                assigned_member = member

        if assigned_member is None:
            continue

        analyst_key = assigned_member.get("analyst")
        ai_history = histories.get(workspace.get("key"), [])

        stream = _stream_for_workspace(user, workspace)
        team_messages = _load_team_history(user, workspace, stream, roles_payload)
        submission_state = _submission_state_for_workspace(fixture, workspace, user_lookup)
        submission = ExperimentSubmission.objects.filter(
            user=user, workspace_key=workspace.get("key")
        ).first()

        user_workspaces.append(
            {
                "key": workspace.get("key"),
                "team_id": workspace.get("team_id", workspace.get("key")),
                "case_name": workspace.get("title", workspace.get("key")),
                "team_label": assigned_member.get("role", ""),
                "summary": workspace.get("summary", ""),
                "team_briefing_html": workspace.get("team_briefing_html", ""),
                "panel_title": workspace.get("panel_title", "Briefing & Notes"),
                "team_tab_label": workspace.get("team_tab_label", "Team briefing"),
                "clues_tab_label": workspace.get("clues_tab_label", "Your Clues"),
                "ai_panel_title": workspace.get("ai_panel_title", "AI Assistant"),
                "ai_attitude": workspace.get("ai_attitude", ""),
                "analyst_key": analyst_key,
                "answer_choices": _answer_choices_for_analyst(analyst_key),
                "submission": {
                    "choice": submission.individual_choice if submission else "",
                    "submitted_at": submission.individual_submitted_at.isoformat()
                    if submission and submission.individual_submitted_at
                    else None,
                    "team_ready": bool(submission and submission.team_ready),
                    "team_ready_at": submission.team_ready_at.isoformat()
                    if submission and submission.team_ready_at
                    else None,
                },
                "submission_state": submission_state,
                "team_members": [
                    user_lookup.get(
                        member.get("email", "").lower(),
                        member.get("full_name", member.get("email", "Participant")),
                    )
                    for member in members
                ],
                "roles": roles_payload,
                "instructions": workspace.get("instructions", []),
                "team_messages": team_messages,
                "team_chat_enabled": bool(stream and workspace.get("topic_name")),
                "ai_history": ai_history,
                "user_briefing": assigned_member.get("briefing", ""),
                "user_job_html": assigned_member.get("job_html", ""),
                "user_clues_html": assigned_member.get("clues_html", ""),
            }
        )

    return user_workspaces


def _scratchpad_map_for_user(
    user: UserProfile, fixture: Dict[str, Any], batch_id: str
) -> Dict[str, str]:
    notes = {workspace_key: "" for workspace_key in _workspace_keys_for_batch(fixture, batch_id)}
    qs = ExperimentScratchpad.objects.filter(user=user, workspace_key__in=notes.keys())
    for entry in qs:
        notes[entry.workspace_key] = entry.content
    return notes


def _history_entry(role: str, content: str) -> Dict[str, str]:
    return {
        "role": role,
        "content": content,
        "timestamp": timezone.now().isoformat(),
    }


def _typing_cache_key(workspace_key: str) -> str:
    return f"experiment:typing:{workspace_key}"


def _update_typing_cache(workspace_key: str, user: UserProfile, is_typing: bool) -> None:
    key = _typing_cache_key(workspace_key)
    now_ts = timezone.now().timestamp()
    payload = cache.get(key, {}) or {}
    updated: Dict[str, Dict[str, str | float]] = {}
    for user_id, entry in payload.items():
        try:
            ts = float(entry.get("timestamp", 0))
        except (TypeError, ValueError):
            continue
        if now_ts - ts <= TEAM_TYPING_STALE_SECONDS:
            updated[str(user_id)] = {
                "name": entry.get("name", ""),
                "timestamp": ts,
            }
    if is_typing:
        updated[str(user.id)] = {"name": user.full_name, "timestamp": now_ts}
    else:
        updated.pop(str(user.id), None)
    cache.set(key, updated, timeout=TEAM_TYPING_TTL_SECONDS)


def _get_typing_names(workspace_key: str, *, exclude_user: UserProfile) -> List[str]:
    key = _typing_cache_key(workspace_key)
    now_ts = timezone.now().timestamp()
    payload = cache.get(key, {}) or {}
    names: List[str] = []
    updated: Dict[str, Dict[str, str | float]] = {}
    for user_id, entry in payload.items():
        try:
            ts = float(entry.get("timestamp", 0))
        except (TypeError, ValueError):
            continue
        if now_ts - ts > TEAM_TYPING_STALE_SECONDS:
            continue
        updated[str(user_id)] = {
            "name": entry.get("name", ""),
            "timestamp": ts,
        }
        if str(user_id) != str(exclude_user.id):
            name = entry.get("name")
            if name:
                names.append(name)
    if updated != payload:
        cache.set(key, updated, timeout=TEAM_TYPING_TTL_SECONDS)
    return names


def _log_submission_event(
    user: UserProfile,
    workspace_key: str,
    event_type: str,
    payload: Dict[str, Any],
) -> None:
    ExperimentSubmissionEvent.objects.create(
        user=user,
        workspace_key=workspace_key,
        event_type=event_type,
        payload=payload,
    )


@login_required
@require_http_methods(["POST"])
def experiment_workspace_switch(request: HttpRequest) -> HttpResponse:
    try:
        data = json.loads(request.body.decode())
    except json.JSONDecodeError:
        return json_response("error", _("Invalid payload."), status=400)

    from_workspace_key = (data.get("from_workspace_key") or "").strip()
    to_workspace_key = (data.get("to_workspace_key") or "").strip()
    client_timestamp = data.get("client_timestamp")

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return json_response("error", _("Unknown batch."), status=400)

    valid_workspace_keys = _workspace_keys_for_batch(fixture, batch_id)
    if (
        not from_workspace_key
        or not to_workspace_key
        or from_workspace_key not in valid_workspace_keys
        or to_workspace_key not in valid_workspace_keys
    ):
        return json_response("error", _("Unknown workspace."), status=400)

    _log_submission_event(
        request.user,
        to_workspace_key,
        "workspace_switch",
        {
            "from_workspace_key": from_workspace_key,
            "to_workspace_key": to_workspace_key,
            "batch_id": batch_id,
            "client_timestamp": client_timestamp,
            "server_timestamp": timezone.now().isoformat(),
        },
    )

    return json_success(request, {"logged": True})


@login_required
def experiment_dashboard(request: HttpRequest) -> HttpResponse:
    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return redirect("experiment_batch_select")

    participant_slug = _participant_slug_for_email(request.user.delivery_email)
    if (
        participant_slug
        and _is_survey_completed(
            request,
            user=request.user,
            batch_id=batch_id,
            participant_slug=participant_slug,
            stage=POST_SURVEY_STAGE,
        )
    ):
        return _render_experiment_complete_page(request, batch_id=batch_id)

    if (
        participant_slug
        and _all_user_workspaces_team_submitted(
            fixture, batch_id=batch_id, user_email=request.user.delivery_email
        )
        and not _is_survey_completed(
            request,
            user=request.user,
            batch_id=batch_id,
            participant_slug=participant_slug,
            stage=POST_SURVEY_STAGE,
        )
    ):
        request.session[SURVEY_PENDING_SESSION_KEY] = {
            "batch_id": batch_id,
            "participant_slug": participant_slug,
            "survey_stage": POST_SURVEY_STAGE,
        }
        survey_url = _qualtrics_survey_url_for_participant(
            batch_id=batch_id,
            participant_slug=participant_slug,
            participant_name=request.user.full_name or participant_slug,
            survey_stage=POST_SURVEY_STAGE,
        )
        return redirect(survey_url)

    workspaces = get_user_workspaces(request.user, batch_id=batch_id)
    payload = {
        "current_user_name": request.user.full_name,
        "batch_id": batch_id,
        "workspaces": workspaces,
        "scratchpads": _scratchpad_map_for_user(request.user, fixture, batch_id),
    }
    context = {
        "experiment_payload": payload,
        "current_user_name": request.user.full_name,
        "scratchpad_save_url": reverse("experiment_scratchpad"),
        "experiment_logout_url": reverse("experiment_exit"),
        "experiment_station_url": reverse("experiment_station_batch", kwargs={"batch_id": batch_id}),
        "experiment_ai_url": reverse("experiment_ai_message"),
        "experiment_team_url": reverse("experiment_team_message"),
    }
    return render(request, "zerver/experiment_dashboard.html", context)


def experiment_dashboard_by_slug(
    request: HttpRequest, batch_id: str, participant_slug: str
) -> HttpResponse:
    if settings.PRODUCTION:
        raise Http404

    if not _is_valid_batch_id(batch_id):
        raise Http404

    fixture = _load_fixture()
    if batch_id not in _available_batch_ids(fixture):
        raise Http404

    participants = _participant_map()
    participant = participants.get(participant_slug)
    if participant is None:
        raise Http404

    request.session[BATCH_SESSION_KEY] = batch_id

    if not request.user.is_authenticated:
        return redirect("experiment_station_batch", batch_id=batch_id)

    if request.user.delivery_email.lower() != participant.get("email", "").lower():
        return redirect("experiment_station_batch", batch_id=batch_id)

    if request.method == "POST" and request.POST.get("action") == "complete_survey":
        _mark_survey_completed(
            request,
            user=request.user,
            batch_id=batch_id,
            participant_slug=participant_slug,
            stage=PRE_SURVEY_STAGE,
        )
        return redirect("experiment_dashboard_batch", batch_id=batch_id, participant_slug=participant_slug)

    if _is_survey_completed(
        request,
        user=request.user,
        batch_id=batch_id,
        participant_slug=participant_slug,
        stage=POST_SURVEY_STAGE,
    ):
        return _render_experiment_complete_page(request, batch_id=batch_id)

    if not _is_survey_completed(
        request,
        user=request.user,
        batch_id=batch_id,
        participant_slug=participant_slug,
        stage=PRE_SURVEY_STAGE,
    ):
        request.session[SURVEY_PENDING_SESSION_KEY] = {
            "batch_id": batch_id,
            "participant_slug": participant_slug,
            "survey_stage": PRE_SURVEY_STAGE,
        }
        survey_url = _qualtrics_survey_url_for_participant(
            batch_id=batch_id,
            participant_slug=participant_slug,
            participant_name=participant.get("full_name", participant_slug),
            survey_stage=PRE_SURVEY_STAGE,
        )
        return redirect(survey_url)

    if _all_user_workspaces_team_submitted(
        fixture, batch_id=batch_id, user_email=request.user.delivery_email
    ) and not _is_survey_completed(
        request,
        user=request.user,
        batch_id=batch_id,
        participant_slug=participant_slug,
        stage=POST_SURVEY_STAGE,
    ):
        request.session[SURVEY_PENDING_SESSION_KEY] = {
            "batch_id": batch_id,
            "participant_slug": participant_slug,
            "survey_stage": POST_SURVEY_STAGE,
        }
        survey_url = _qualtrics_survey_url_for_participant(
            batch_id=batch_id,
            participant_slug=participant_slug,
            participant_name=participant.get("full_name", participant_slug),
            survey_stage=POST_SURVEY_STAGE,
        )
        return redirect(survey_url)

    return experiment_dashboard(request)


@login_required
def experiment_survey_complete(request: HttpRequest) -> HttpResponse:
    pending = request.session.get(SURVEY_PENDING_SESSION_KEY) or {}
    batch_id = (
        pending.get("batch_id")
        or request.GET.get("batch_id")
        or request.session.get(BATCH_SESSION_KEY)
    )
    participant_slug = (
        pending.get("participant_slug")
        or request.GET.get("participant_slug")
        or _participant_slug_for_email(request.user.delivery_email)
    )
    expected_slug = _participant_slug_for_email(request.user.delivery_email)
    if expected_slug:
        participant_slug = expected_slug

    survey_stage = pending.get("survey_stage") or request.GET.get("survey_stage")
    if survey_stage not in {PRE_SURVEY_STAGE, POST_SURVEY_STAGE}:
        survey_stage = PRE_SURVEY_STAGE
        if batch_id and participant_slug:
            fixture = _load_fixture()
            if _is_survey_completed(
                request,
                user=request.user,
                batch_id=batch_id,
                participant_slug=participant_slug,
                stage=PRE_SURVEY_STAGE,
            ) and _all_user_workspaces_team_submitted(
                fixture, batch_id=batch_id, user_email=request.user.delivery_email
            ):
                survey_stage = POST_SURVEY_STAGE

    continue_url = reverse("home")

    if batch_id and participant_slug:
        _mark_survey_completed(
            request,
            user=request.user,
            batch_id=batch_id,
            participant_slug=participant_slug,
            stage=survey_stage,
        )
        if survey_stage == POST_SURVEY_STAGE:
            request.session.pop(SURVEY_PENDING_SESSION_KEY, None)
            return _render_experiment_complete_page(request, batch_id=batch_id)
        else:
            continue_url = reverse(
                "experiment_dashboard_batch",
                kwargs={"batch_id": batch_id, "participant_slug": participant_slug},
            )
    request.session.pop(SURVEY_PENDING_SESSION_KEY, None)

    return redirect(continue_url)


@login_required
@require_http_methods(["POST"])
def experiment_scratchpad(request: HttpRequest) -> HttpResponse:
    try:
        data = json.loads(request.body.decode())
    except json.JSONDecodeError:
        return json_response("error", _("Invalid payload."), status=400)

    workspace_key = data.get("workspace_key")
    content = data.get("content", "")

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return json_response("error", _("Unknown batch."), status=400)
    if not workspace_key or workspace_key not in _workspace_keys_for_batch(fixture, batch_id):
        return json_response("error", _("Unknown workspace."), status=400)

    note, _ = ExperimentScratchpad.objects.get_or_create(
        user=request.user, workspace_key=workspace_key
    )
    note.content = content
    note.save(update_fields=["content", "last_updated"])

    return json_success(request, {"workspace_key": workspace_key})


def _call_grok(messages: List[Dict[str, str]]) -> str:
    if not settings.X_API_KEY:
        return "Grok API key is not configured."

    endpoint = f"{settings.X_API_URL.rstrip('/')}/chat/completions"
    payload = {
        "model": settings.X_AI_MODEL,
        "messages": messages,
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {settings.X_API_KEY}",
        "User-Agent": "experiment-ai-panel/0.1 (+https://zulip.com)",
    }

    req = urllib.request.Request(
        url=endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    last_exc: Exception | None = None
    max_attempts = 2
    for attempt in range(1, max_attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=settings.GROK_TIMEOUT_SECONDS) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as exc:
            last_exc = exc
            is_timeout = isinstance(exc, (TimeoutError, socket.timeout))
            if isinstance(exc, urllib.error.URLError):
                reason = getattr(exc, "reason", None)
                is_timeout = is_timeout or isinstance(reason, (TimeoutError, socket.timeout))
            if not is_timeout or attempt >= max_attempts:
                raise
            time.sleep(0.4)
    else:
        if last_exc is not None:
            raise last_exc
        raise ValueError("Empty Grok response")

    choices = data.get("choices") or []
    if not choices:
        raise ValueError("Empty Grok response")
    content = choices[0].get("message", {}).get("content", "").strip()
    if not content:
        raise ValueError("Empty Grok response")
    return content


@login_required
@require_http_methods(["POST"])
def experiment_ai_message(request: HttpRequest) -> HttpResponse:
    try:
        data = json.loads(request.body.decode())
    except json.JSONDecodeError:
        return json_response("error", _("Invalid payload."), status=400)

    workspace_key = data.get("workspace_key")
    message = (data.get("message") or "").strip()

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return json_response("error", _("Unknown batch."), status=400)
    if not workspace_key or workspace_key not in _workspace_keys_for_batch(fixture, batch_id):
        return json_response("error", _("Unknown workspace."), status=400)
    if not message:
        return json_response("error", _("Message is empty."), status=400)

    convo, _ = ExperimentAIConversation.objects.get_or_create(
        user=request.user, workspace_key=workspace_key
    )
    history = convo.history or []
    max_history = getattr(settings, "BOT_MAX_HISTORY_MESSAGES", 20)

    convo_messages: List[Dict[str, str]] = [
        {"role": "system", "content": settings.SYSTEM_PROMPT}
    ]
    convo_messages.extend(
        {"role": entry.get("role"), "content": entry.get("content", "")}
        for entry in history[-max_history:]
        if entry.get("role") and entry.get("content")
    )
    convo_messages.append({"role": "user", "content": message})

    started_at = time.perf_counter()
    try:
        reply = _call_grok(convo_messages)
    except (urllib.error.URLError, ValueError, json.JSONDecodeError) as exc:
        elapsed_ms = int((time.perf_counter() - started_at) * 1000)
        timeout_detected = isinstance(exc, (TimeoutError, socket.timeout))
        if isinstance(exc, urllib.error.URLError):
            reason = getattr(exc, "reason", None)
            timeout_detected = timeout_detected or isinstance(
                reason, (TimeoutError, socket.timeout)
            )

        if timeout_detected:
            history.append(_history_entry("user", message))
            convo.history = history[-max_history:]
            convo.save(update_fields=["history", "last_updated"])
            _log_submission_event(
                request.user,
                workspace_key,
                "ai_timeout_fallback",
                {
                    "duration_ms": elapsed_ms,
                    "prompt_chars": len(message),
                    "history_messages": len(convo_messages),
                    "model": settings.X_AI_MODEL,
                },
            )
            return json_success(
                request,
                {
                    "workspace_key": workspace_key,
                    "history": convo.history,
                    "timeout_error": True,
                    "error_message": "Error sending message.",
                },
            )

        _log_submission_event(
            request.user,
            workspace_key,
            "ai_error",
            {
                "duration_ms": elapsed_ms,
                "error": str(exc),
                "prompt_chars": len(message),
                "history_messages": len(convo_messages),
            },
        )
        return json_response("error", str(exc), status=502)
    elapsed_ms = int((time.perf_counter() - started_at) * 1000)
    _log_submission_event(
        request.user,
        workspace_key,
        "ai_response",
        {
            "duration_ms": elapsed_ms,
            "prompt_chars": len(message),
            "response_chars": len(reply),
            "history_messages": len(convo_messages),
            "model": settings.X_AI_MODEL,
        },
    )

    history.append(_history_entry("user", message))
    history.append(_history_entry("assistant", reply))
    convo.history = history[-max_history * 2 :]
    convo.save(update_fields=["history", "last_updated"])

    return json_success(
        request,
        {
            "workspace_key": workspace_key,
            "reply": reply,
            "history": convo.history,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def experiment_team_history(request: HttpRequest) -> HttpResponse:
    if request.method == "GET":
        workspace_key = request.GET.get("workspace_key")
    else:
        try:
            data = json.loads(request.body.decode())
        except json.JSONDecodeError:
            return json_response("error", _("Invalid payload."), status=400)
        workspace_key = data.get("workspace_key")

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return json_response("error", _("Unknown batch."), status=400)
    if not workspace_key or workspace_key not in _workspace_keys_for_batch(fixture, batch_id):
        return json_response("error", _("Unknown workspace."), status=400)

    workspace_spec = _get_workspace_spec(workspace_key)
    if not workspace_spec:
        return json_response("error", _("Unknown workspace."), status=400)

    stream = _stream_for_workspace(request.user, workspace_spec)
    if not stream or not workspace_spec.get("topic_name"):
        return json_response("error", _("Workspace messaging is not configured."), status=400)

    roles_payload = []
    members = workspace_spec.get("members", [])
    for idx, member in enumerate(members):
        color, icon = _workspace_palette(idx)
        member_email = member.get("email", "")
        color = member.get("color") or color
        roles_payload.append(
            {
                "name": _fixture_user_lookup().get(member_email.lower(), member_email or "Participant"),
                "role": member.get("role", "Analyst"),
                "color": color,
                "icon": icon,
                "email": member_email.lower(),
                "avatar": _cache_bust_static(member.get("avatar")),
            }
        )

    messages = _load_team_history(request.user, workspace_spec, stream, roles_payload)
    return json_success(request, {"workspace_key": workspace_key, "messages": messages})


@login_required
@require_http_methods(["GET", "POST"])
def experiment_team_typing(request: HttpRequest) -> HttpResponse:
    if request.method == "GET":
        workspace_key = request.GET.get("workspace_key")
        is_typing = None
    else:
        try:
            data = json.loads(request.body.decode())
        except json.JSONDecodeError:
            return json_response("error", _("Invalid payload."), status=400)
        workspace_key = data.get("workspace_key")
        is_typing = data.get("typing")

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return json_response("error", _("Unknown batch."), status=400)
    if not workspace_key or workspace_key not in _workspace_keys_for_batch(fixture, batch_id):
        return json_response("error", _("Unknown workspace."), status=400)

    workspace_spec = _get_workspace_spec(workspace_key)
    if not workspace_spec:
        return json_response("error", _("Unknown workspace."), status=400)

    stream = _stream_for_workspace(request.user, workspace_spec)
    if not stream or not workspace_spec.get("topic_name"):
        return json_response("error", _("Workspace messaging is not configured."), status=400)

    if request.method == "POST":
        if not isinstance(is_typing, bool):
            return json_response("error", _("Invalid typing value."), status=400)
        _update_typing_cache(workspace_key, request.user, is_typing)

    names = _get_typing_names(workspace_key, exclude_user=request.user)
    return json_success(request, {"workspace_key": workspace_key, "typing": names})


@login_required
@require_http_methods(["GET", "POST"])
def experiment_submission(request: HttpRequest) -> HttpResponse:
    if request.method == "GET":
        workspace_key = request.GET.get("workspace_key")
        action = "status"
        choice = None
        desired = None
    else:
        try:
            data = json.loads(request.body.decode())
        except json.JSONDecodeError:
            return json_response("error", _("Invalid payload."), status=400)
        workspace_key = data.get("workspace_key")
        action = data.get("action")
        choice = data.get("choice")
        desired = data.get("ready")

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return json_response("error", _("Unknown batch."), status=400)
    if not workspace_key or workspace_key not in _workspace_keys_for_batch(fixture, batch_id):
        return json_response("error", _("Unknown workspace."), status=400)

    workspace_spec = _get_workspace_spec(workspace_key)
    if not workspace_spec:
        return json_response("error", _("Unknown workspace."), status=400)

    team_submission = ExperimentTeamSubmission.objects.filter(
        workspace_key=workspace_key
    ).first()
    if team_submission and request.method == "POST":
        return json_response("error", _("Team answer already submitted."), status=400)

    submission, created = ExperimentSubmission.objects.get_or_create(
        user=request.user, workspace_key=workspace_key
    )

    if request.method == "POST":
        if action == "set_choice":
            if not isinstance(choice, str):
                return json_response("error", _("Invalid choice."), status=400)
            choice = choice.strip()[:SUBMISSION_MAX_CHOICE_LEN]
            if choice != submission.individual_choice:
                previous = submission.individual_choice
                submission.individual_choice = choice
                submission.individual_submitted_at = None
                submission.team_ready = False
                submission.team_ready_at = None
                submission.save(
                    update_fields=[
                        "individual_choice",
                        "individual_submitted_at",
                        "team_ready",
                        "team_ready_at",
                        "last_updated",
                    ]
                )
                _log_submission_event(
                    request.user,
                    workspace_key,
                    "individual_choice",
                    {"previous": previous, "choice": choice},
                )
        elif action == "submit_individual":
            if not submission.individual_choice:
                return json_response("error", _("Choose an answer first."), status=400)
            submission.individual_submitted_at = timezone.now()
            submission.save(update_fields=["individual_submitted_at", "last_updated"])
            _log_submission_event(
                request.user,
                workspace_key,
                "individual_submit",
                {"choice": submission.individual_choice},
            )
        elif action == "unsubmit_individual":
            submission.individual_submitted_at = None
            submission.team_ready = False
            submission.team_ready_at = None
            submission.save(
                update_fields=[
                    "individual_submitted_at",
                    "team_ready",
                    "team_ready_at",
                    "last_updated",
                ]
            )
            _log_submission_event(
                request.user,
                workspace_key,
                "individual_unsubmit",
                {},
            )
        elif action == "team_ready":
            if not isinstance(desired, bool):
                return json_response("error", _("Invalid ready state."), status=400)
            if not submission.individual_submitted_at:
                return json_response("error", _("Submit your answer first."), status=400)
            submission.team_ready = desired
            submission.team_ready_at = timezone.now() if desired else None
            submission.save(update_fields=["team_ready", "team_ready_at", "last_updated"])
            _log_submission_event(
                request.user,
                workspace_key,
                "team_ready" if desired else "team_unready",
                {},
            )
        else:
            return json_response("error", _("Unknown action."), status=400)

        members = workspace_spec.get("members", [])
        emails = [member.get("email", "").lower() for member in members if member.get("email")]
        profiles = {
            profile.delivery_email.lower(): profile
            for profile in UserProfile.objects.filter(delivery_email__in=emails)
        }
        submissions = {
            submission.user_id: submission
            for submission in ExperimentSubmission.objects.filter(
                user_id__in=[profile.id for profile in profiles.values()],
                workspace_key=workspace_key,
            )
        }
        all_ready = all(
            submissions.get(profile.id) and submissions[profile.id].team_ready
            for profile in profiles.values()
        )
        if all_ready and not ExperimentTeamSubmission.objects.filter(
            workspace_key=workspace_key
        ).exists():
            analyst_order = _analyst_order_for_workspace(fixture, workspace_spec)
            analyst_choice: Dict[str, str] = {}
            for member in members:
                email = member.get("email", "").lower()
                profile = profiles.get(email)
                if not profile:
                    continue
                member_submission = submissions.get(profile.id)
                if not member_submission or not member_submission.individual_choice:
                    analyst_choice = {}
                    break
                analyst_choice[member.get("analyst")] = member_submission.individual_choice
            if analyst_choice and all(
                analyst_key in analyst_choice for analyst_key in analyst_order
            ):
                team_answer = "".join(analyst_choice[key] for key in analyst_order)
                ExperimentTeamSubmission.objects.create(
                    workspace_key=workspace_key,
                    team_answer=team_answer,
                    submitted_by_emails=list(profiles.keys()),
                )
                _log_submission_event(
                    request.user,
                    workspace_key,
                    "team_submit",
                    {"answer": team_answer},
                )

    user_lookup = _fixture_user_lookup()
    post_survey_url: Optional[str] = None
    participant_slug = _participant_slug_for_email(request.user.delivery_email)
    if participant_slug and _all_user_workspaces_team_submitted(
        fixture, batch_id=batch_id, user_email=request.user.delivery_email
    ) and not _is_survey_completed(
        request,
        user=request.user,
        batch_id=batch_id,
        participant_slug=participant_slug,
        stage=POST_SURVEY_STAGE,
    ):
        request.session[SURVEY_PENDING_SESSION_KEY] = {
            "batch_id": batch_id,
            "participant_slug": participant_slug,
            "survey_stage": POST_SURVEY_STAGE,
        }
        post_survey_url = _qualtrics_survey_url_for_participant(
            batch_id=batch_id,
            participant_slug=participant_slug,
            participant_name=request.user.full_name or participant_slug,
            survey_stage=POST_SURVEY_STAGE,
        )

    return json_success(
        request,
        {
            "workspace_key": workspace_key,
            "submission": _submission_state_for_workspace(
                fixture, workspace_spec, user_lookup
            ),
            "self": {
                "choice": submission.individual_choice,
                "submitted_at": submission.individual_submitted_at.isoformat()
                if submission.individual_submitted_at
                else None,
                "team_ready": submission.team_ready,
                "team_ready_at": submission.team_ready_at.isoformat()
                if submission.team_ready_at
                else None,
            },
            "post_survey_url": post_survey_url,
        },
    )


@login_required
@require_http_methods(["POST"])
def experiment_team_message(request: HttpRequest) -> HttpResponse:
    try:
        data = json.loads(request.body.decode())
    except json.JSONDecodeError:
        return json_response("error", _("Invalid payload."), status=400)

    workspace_key = data.get("workspace_key")
    message = (data.get("message") or "").strip()
    reply_to = data.get("reply_to")

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return json_response("error", _("Unknown batch."), status=400)
    if not workspace_key or workspace_key not in _workspace_keys_for_batch(fixture, batch_id):
        return json_response("error", _("Unknown workspace."), status=400)
    if not message:
        return json_response("error", _("Message is empty."), status=400)

    workspace_spec = _get_workspace_spec(workspace_key)
    if not workspace_spec:
        return json_response("error", _("Unknown workspace."), status=400)

    stream = _stream_for_workspace(request.user, workspace_spec)
    topic_name = workspace_spec.get("topic_name")

    if not stream or not topic_name:
        return json_response("error", _("Workspace messaging is not configured."), status=400)

    color_map: Dict[str, str] = {}
    members = workspace_spec.get("members", [])
    for idx, member in enumerate(members):
        color, _ = _workspace_palette(idx)
        color_map[member.get("email", "").lower()] = member.get("color") or color

    client = get_client("experiment_dashboard")
    try:
        message_id = check_send_stream_message_by_id(
            request.user,
            client,
            stream.id,
            topic_name,
            message,
            realm=request.user.realm,
        )
    except JsonableError as exc:
        return json_response("error", str(exc), status=400)

    saved_message = (
        Message.objects.select_related("sender")
        .only("id", "content", "date_sent", "sender__full_name")
        .get(id=message_id)
    )

    reply_payload: Optional[Dict[str, Any]] = None
    if reply_to:
        try:
            reply_to_id = int(reply_to)
        except (TypeError, ValueError):
            reply_to_id = 0
        if reply_to_id:
            recipient = _recipient_for_stream(stream)
            parent = (
                Message.objects.filter(
                    id=reply_to_id, recipient=recipient, subject__iexact=topic_name
                )
                .select_related("sender")
                .only("id", "content", "date_sent", "sender__full_name")
                .first()
            )
            if parent:
                ExperimentTeamReply.objects.update_or_create(
                    workspace_key=workspace_key,
                    message_id=saved_message.id,
                    defaults={
                        "parent_message_id": parent.id,
                        "user": request.user,
                    },
                )
                reply_payload = _serialize_team_message(parent)

    shade = color_map.get(request.user.delivery_email.lower())
    payload = _serialize_team_message(saved_message, shade)
    if reply_payload:
        payload["reply_to"] = reply_payload
    return json_success(
        request,
        {
            "workspace_key": workspace_key,
            "message": payload,
        },
    )


@login_required
@require_http_methods(["POST"])
def experiment_team_reaction(request: HttpRequest) -> HttpResponse:
    try:
        data = json.loads(request.body.decode())
    except json.JSONDecodeError:
        return json_response("error", _("Invalid payload."), status=400)

    workspace_key = data.get("workspace_key")
    emoji = (data.get("emoji") or "").strip()
    message_id = data.get("message_id")

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return json_response("error", _("Unknown batch."), status=400)
    if not workspace_key or workspace_key not in _workspace_keys_for_batch(fixture, batch_id):
        return json_response("error", _("Unknown workspace."), status=400)
    if not emoji:
        return json_response("error", _("Missing emoji."), status=400)
    try:
        message_id_int = int(message_id)
    except (TypeError, ValueError):
        return json_response("error", _("Invalid message id."), status=400)

    workspace_spec = _get_workspace_spec(workspace_key)
    if not workspace_spec:
        return json_response("error", _("Unknown workspace."), status=400)

    stream = _stream_for_workspace(request.user, workspace_spec)
    topic_name = workspace_spec.get("topic_name")
    if not stream or not topic_name:
        return json_response("error", _("Workspace messaging is not configured."), status=400)

    recipient = _recipient_for_stream(stream)
    if recipient is None:
        return json_response("error", _("Workspace messaging is not configured."), status=400)

    message_exists = Message.objects.filter(
        id=message_id_int, recipient=recipient, subject__iexact=topic_name
    ).exists()
    if not message_exists:
        return json_response("error", _("Unknown message."), status=400)

    existing = ExperimentTeamReaction.objects.filter(
        user=request.user,
        workspace_key=workspace_key,
        message_id=message_id_int,
        emoji=emoji,
    ).first()
    if existing:
        existing.delete()
    else:
        ExperimentTeamReaction.objects.create(
            user=request.user,
            workspace_key=workspace_key,
            message_id=message_id_int,
            emoji=emoji,
        )

    reactions_qs = (
        ExperimentTeamReaction.objects.filter(
            workspace_key=workspace_key, message_id=message_id_int
        )
        .select_related("user")
        .order_by("created_at", "id")
    )
    reactions_map = _reaction_payload(list(reactions_qs))
    return json_success(
        request,
        {"message_id": message_id_int, "reactions": reactions_map.get(message_id_int, [])},
    )


def experiment_station(request: HttpRequest, batch_id: Optional[str] = None) -> HttpResponse:
    if settings.PRODUCTION:
        raise Http404

    fixture = _load_fixture()
    if batch_id and _is_valid_batch_id(batch_id):
        request.session[BATCH_SESSION_KEY] = batch_id
    batch_id = _selected_batch_id(request, fixture)
    if not batch_id:
        return redirect("experiment_batch_select")

    participants = []
    for participant in get_experiment_users():
        slug = _participant_slug(participant.get("full_name", ""))
        participants.append(
            {
                **participant,
                "slug": slug,
                "next_url": f"/{batch_id}/{slug}",
            }
        )

    context = {
        "participants": participants,
        "batch_id": batch_id,
        "batch_select_url": reverse("home"),
        "devlogin_url": reverse("login-local"),
    }
    return render(request, "zerver/experiment_station.html", context)


@login_required
@require_http_methods(["POST"])
def experiment_exit(request: HttpRequest) -> HttpResponse:
    try:
        data = json.loads(request.body.decode())
    except json.JSONDecodeError:
        return json_response("error", _("Invalid payload."), status=400)

    if data.get("code") != ADMIN_EXIT_CODE:
        return json_response("error", _("Incorrect passcode."), status=403)

    fixture = _load_fixture()
    batch_id = _selected_batch_id(request, fixture)
    logout(request)
    if batch_id:
        return json_success(
            request,
            {"redirect": reverse("experiment_station_batch", kwargs={"batch_id": batch_id})},
        )
    return json_success(request, {"redirect": reverse("home")})


def _is_valid_batch_id(batch_id: str) -> bool:
    return bool(batch_id) and batch_id.replace("-", "").replace("_", "").isalnum()


def experiment_batch_select(request: HttpRequest) -> HttpResponse:
    if settings.PRODUCTION:
        raise Http404

    fixture = _load_fixture()
    batch_ids = _available_batch_ids(fixture)
    error = ""

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            new_batch = (request.POST.get("new_batch_id") or "").strip()
            if not _is_valid_batch_id(new_batch):
                error = "Batch IDs must be letters/numbers plus - or _."
            elif new_batch in batch_ids:
                error = "That batch already exists."
            else:
                extras = _load_extra_batches()
                extras.append(new_batch)
                _save_extra_batches(extras)
                request.session[BATCH_SESSION_KEY] = new_batch
                return redirect("experiment_station_batch", batch_id=new_batch)
        else:
            selected = request.POST.get("batch_id")
            if selected in batch_ids:
                request.session[BATCH_SESSION_KEY] = selected
                return redirect("experiment_station_batch", batch_id=selected)
            error = "Pick a valid batch."

    context = {
        "batch_ids": batch_ids,
        "error": error,
    }
    return render(request, "zerver/experiment_batch_select.html", context)


@login_required
def experiment_ai_norm_mockups(request: HttpRequest) -> HttpResponse:
    if settings.PRODUCTION:
        raise Http404

    fixture = _load_fixture()
    batch_id = "test4"
    participant_slug = "riley"
    participants = _participant_map()
    participant = participants.get(participant_slug)
    if participant is None:
        raise Http404

    participant_email = (participant.get("email") or "").lower()
    user_lookup = _fixture_user_lookup()
    workspaces: List[Dict[str, Any]] = []
    for workspace in iter_workspaces(
        fixture, batch_ids=[batch_id], extra_batch_ids=_load_extra_batches()
    ):
        members = workspace.get("members", [])
        assigned_member = None
        roles_payload: List[Dict[str, Any]] = []
        for idx, member in enumerate(members):
            color, icon = _workspace_palette(idx)
            member_email = (member.get("email") or "").lower()
            display_name = user_lookup.get(
                member_email, member.get("full_name", member.get("email", "Participant"))
            )
            roles_payload.append(
                {
                    "name": display_name,
                    "role": member.get("role", "Analyst"),
                    "color": member.get("color") or color,
                    "icon": icon,
                    "email": member_email,
                    "avatar": _cache_bust_static(member.get("avatar")),
                }
            )
            if member_email == participant_email:
                assigned_member = member

        if assigned_member is None:
            continue

        workspace_key = workspace.get("key", "")
        workspaces.append(
            {
                "key": f"mock::{workspace_key}",
                "team_id": workspace.get("team_id", workspace_key),
                "case_name": workspace.get("title", workspace_key),
                "team_label": assigned_member.get("role", ""),
                "summary": workspace.get("summary", ""),
                "team_briefing_html": workspace.get("team_briefing_html", ""),
                "panel_title": workspace.get("panel_title", "Briefing & Notes"),
                "team_tab_label": workspace.get("team_tab_label", "Team Briefing"),
                "clues_tab_label": workspace.get("clues_tab_label", "Provided Clues"),
                "ai_panel_title": workspace.get("ai_panel_title", "AI Assistant"),
                "ai_attitude": workspace.get("ai_attitude", ""),
                "analyst_key": assigned_member.get("analyst"),
                "answer_choices": _answer_choices_for_analyst(assigned_member.get("analyst")),
                "submission": {
                    "choice": "",
                    "submitted_at": None,
                    "team_ready": False,
                    "team_ready_at": None,
                },
                "submission_state": {
                    "members": [
                        {
                            "name": role.get("name"),
                            "email": role.get("email"),
                            "analyst": next(
                                (
                                    member.get("analyst")
                                    for member in members
                                    if (member.get("email") or "").lower() == role.get("email")
                                ),
                                "",
                            ),
                            "submitted": False,
                            "submitted_at": None,
                            "team_ready": False,
                            "team_ready_at": None,
                        }
                        for role in roles_payload
                    ],
                    "team": {
                        "submitted": False,
                        "submitted_at": None,
                        "answer": "",
                        "all_ready": False,
                    },
                },
                "team_members": [role.get("name") for role in roles_payload if role.get("name")],
                "roles": roles_payload,
                "instructions": workspace.get("instructions", []),
                "team_messages": [],
                "team_chat_enabled": True,
                "ai_history": [],
                "user_briefing": assigned_member.get("briefing", ""),
                "user_job_html": assigned_member.get("job_html", ""),
                "user_clues_html": assigned_member.get("clues_html", ""),
            }
        )

    payload = {
        "current_user_name": participant.get("full_name", "Riley"),
        "batch_id": batch_id,
        "workspaces": workspaces,
        "scratchpads": {workspace.get("key"): "" for workspace in workspaces},
    }
    context = {
        "experiment_payload": payload,
        "current_user_name": payload["current_user_name"],
        "scratchpad_save_url": reverse("experiment_scratchpad"),
        "experiment_logout_url": reverse("experiment_exit"),
        "experiment_station_url": reverse("experiment_station_batch", kwargs={"batch_id": batch_id}),
        "experiment_ai_url": reverse("experiment_ai_message"),
        "experiment_team_url": reverse("experiment_team_message"),
        "mockup_mode": True,
    }
    return render(request, "zerver/experiment_dashboard.html", context)
