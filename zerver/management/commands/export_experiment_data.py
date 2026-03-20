import json
import pathlib
from typing import Any, Dict, List

from django.conf import settings
from django.core.management.base import CommandError
from django.utils import timezone

from zerver.lib.experiment_config import iter_workspaces, load_fixture
from zerver.lib.management import ZulipBaseCommand
from zerver.models import (
    ExperimentAIConversation,
    ExperimentScratchpad,
    ExperimentSubmission,
    ExperimentSubmissionEvent,
    ExperimentTeamSubmission,
    ExperimentTeamReaction,
    ExperimentTeamReply,
    Message,
    Realm,
    Recipient,
    Stream,
)


class Command(ZulipBaseCommand):
    help = "Export experiment conversations, team chat, and scratchpads to a JSON file."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--realm",
            default="zulip",
            help="Short name of the realm to export (default: zulip).",
        )
        parser.add_argument(
            "--config",
            default="tools/experiment_fixture.yaml",
            help="Path to the experiment YAML fixture (default: tools/experiment_fixture.yaml).",
        )
        parser.add_argument(
            "--output",
            default=None,
            help="Destination JSON file. Defaults to exports/experiment_<timestamp>.json",
        )

    def handle(self, *args, **options) -> None:
        realm = Realm.objects.get(string_id=options["realm"])
        config_path = pathlib.Path(options["config"])
        if not config_path.exists():
            raise CommandError(f"Config file not found: {config_path}")

        config = load_fixture(config_path)

        generated_at = timezone.now()
        export_payload: Dict[str, Any] = {
            "generated_at": generated_at.isoformat(),
            "realm": realm.string_id,
            "workspaces": self.collect_workspace_messages(config, realm),
            "ai_conversations": self.collect_ai_conversations(realm),
            "scratchpads": self.collect_scratchpads(realm),
            "submissions": self.collect_submissions(realm),
            "submission_events": self.collect_submission_events(realm),
            "team_submissions": self.collect_team_submissions(),
            "team_reactions": self.collect_team_reactions(realm),
            "team_replies": self.collect_team_replies(realm),
        }

        output_path = self.resolve_output_path(options["output"], generated_at)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as fp:
            json.dump(export_payload, fp, indent=2, ensure_ascii=False)

        self.stdout.write(self.style.SUCCESS(f"Exported experiment data to {output_path}"))

    def collect_workspace_messages(self, config: Dict[str, Any], realm: Realm) -> List[Dict[str, Any]]:
        workspaces: List[Dict[str, Any]] = []
        extra_batches = self.load_extra_batches()
        for workspace in iter_workspaces(config, extra_batch_ids=extra_batches):
            stream_name = workspace.get("stream_name") or workspace.get("channel_name")
            topic_name = workspace.get("topic_name")
            record: Dict[str, Any] = {
                "key": workspace.get("key"),
                "batch_id": workspace.get("batch_id"),
                "team_id": workspace.get("team_id"),
                "scenario_key": workspace.get("scenario_key"),
                "title": workspace.get("title"),
                "stream_name": stream_name,
                "topic_name": topic_name,
                "messages": [],
            }
            if not (stream_name and topic_name):
                record["error"] = "Missing stream_name/topic_name in fixture."
                workspaces.append(record)
                continue

            try:
                stream = Stream.objects.get(realm=realm, name__iexact=stream_name)
                recipient = Recipient.objects.get(type=Recipient.STREAM, type_id=stream.id)
            except Stream.DoesNotExist:
                record["error"] = f"Stream '{stream_name}' not found."
                workspaces.append(record)
                continue
            except Recipient.DoesNotExist:
                record["error"] = f"Recipient for stream '{stream_name}' not found."
                workspaces.append(record)
                continue

            qs = (
                Message.objects.filter(recipient=recipient, subject__iexact=topic_name)
                .select_related("sender")
                .order_by("date_sent", "id")
            )
            messages = [
                {
                    "id": message.id,
                    "sender": message.sender.full_name,
                    "sender_email": message.sender.delivery_email,
                    "time": timezone.localtime(message.date_sent).isoformat(),
                    "content": message.content,
                }
                for message in qs
            ]
            record["messages"] = messages
            workspaces.append(record)
        return workspaces

    def load_extra_batches(self) -> List[str]:
        batches_path = pathlib.Path(settings.DEPLOY_ROOT) / "var" / "experiment_batches.json"
        if not batches_path.exists():
            return []
        try:
            data = json.loads(batches_path.read_text())
        except json.JSONDecodeError:
            return []
        if isinstance(data, dict):
            data = data.get("batch_ids", [])
        if not isinstance(data, list):
            return []
        return [str(item) for item in data if item]

    def collect_ai_conversations(self, realm: Realm) -> List[Dict[str, Any]]:
        conversations: List[Dict[str, Any]] = []
        qs = (
            ExperimentAIConversation.objects.filter(user__realm=realm)
            .select_related("user")
            .order_by("user__delivery_email", "workspace_key")
        )
        for convo in qs:
            conversations.append(
                {
                    "user_full_name": convo.user.full_name,
                    "user_email": convo.user.delivery_email,
                    "workspace_key": convo.workspace_key,
                    "last_updated": timezone.localtime(convo.last_updated).isoformat(),
                    "history": convo.history,
                }
            )
        return conversations

    def collect_scratchpads(self, realm: Realm) -> List[Dict[str, Any]]:
        notes: List[Dict[str, Any]] = []
        qs = (
            ExperimentScratchpad.objects.filter(user__realm=realm)
            .select_related("user")
            .order_by("user__delivery_email", "workspace_key")
        )
        for pad in qs:
            notes.append(
                {
                    "user_full_name": pad.user.full_name,
                    "user_email": pad.user.delivery_email,
                    "workspace_key": pad.workspace_key,
                    "last_updated": timezone.localtime(pad.last_updated).isoformat(),
                    "content": pad.content,
                }
            )
        return notes

    def collect_submissions(self, realm: Realm) -> List[Dict[str, Any]]:
        submissions: List[Dict[str, Any]] = []
        qs = (
            ExperimentSubmission.objects.filter(user__realm=realm)
            .select_related("user")
            .order_by("user__delivery_email", "workspace_key")
        )
        for submission in qs:
            submissions.append(
                {
                    "user_full_name": submission.user.full_name,
                    "user_email": submission.user.delivery_email,
                    "workspace_key": submission.workspace_key,
                    "individual_choice": submission.individual_choice,
                    "individual_submitted_at": timezone.localtime(
                        submission.individual_submitted_at
                    ).isoformat()
                    if submission.individual_submitted_at
                    else None,
                    "team_ready": submission.team_ready,
                    "team_ready_at": timezone.localtime(submission.team_ready_at).isoformat()
                    if submission.team_ready_at
                    else None,
                    "last_updated": timezone.localtime(submission.last_updated).isoformat(),
                }
            )
        return submissions

    def collect_submission_events(self, realm: Realm) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        qs = (
            ExperimentSubmissionEvent.objects.filter(user__realm=realm)
            .select_related("user")
            .order_by("created_at", "id")
        )
        for event in qs:
            events.append(
                {
                    "user_full_name": event.user.full_name,
                    "user_email": event.user.delivery_email,
                    "workspace_key": event.workspace_key,
                    "event_type": event.event_type,
                    "payload": event.payload,
                    "created_at": timezone.localtime(event.created_at).isoformat(),
                }
            )
        return events

    def collect_team_submissions(self) -> List[Dict[str, Any]]:
        records: List[Dict[str, Any]] = []
        qs = ExperimentTeamSubmission.objects.all().order_by("workspace_key")
        for record in qs:
            records.append(
                {
                    "workspace_key": record.workspace_key,
                    "team_answer": record.team_answer,
                    "submitted_at": timezone.localtime(record.submitted_at).isoformat(),
                    "submitted_by_emails": record.submitted_by_emails,
                }
            )
        return records

    def collect_team_reactions(self, realm: Realm) -> List[Dict[str, Any]]:
        records: List[Dict[str, Any]] = []
        qs = (
            ExperimentTeamReaction.objects.filter(user__realm=realm)
            .select_related("user")
            .order_by("created_at", "id")
        )
        for reaction in qs:
            records.append(
                {
                    "workspace_key": reaction.workspace_key,
                    "message_id": reaction.message_id,
                    "emoji": reaction.emoji,
                    "user_full_name": reaction.user.full_name,
                    "user_email": reaction.user.delivery_email,
                    "created_at": timezone.localtime(reaction.created_at).isoformat(),
                }
            )
        return records

    def collect_team_replies(self, realm: Realm) -> List[Dict[str, Any]]:
        records: List[Dict[str, Any]] = []
        qs = (
            ExperimentTeamReply.objects.filter(user__realm=realm)
            .select_related("user")
            .order_by("created_at", "id")
        )
        for reply in qs:
            records.append(
                {
                    "workspace_key": reply.workspace_key,
                    "message_id": reply.message_id,
                    "parent_message_id": reply.parent_message_id,
                    "user_full_name": reply.user.full_name,
                    "user_email": reply.user.delivery_email,
                    "created_at": timezone.localtime(reply.created_at).isoformat(),
                }
            )
        return records

    def resolve_output_path(self, output: str | None, generated_at) -> pathlib.Path:
        if output:
            return pathlib.Path(output)

        timestamp = generated_at.strftime("%Y%m%d_%H%M%S")
        return pathlib.Path("exports") / f"experiment_{timestamp}.json"
