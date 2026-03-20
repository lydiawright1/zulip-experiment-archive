import pathlib
from typing import Dict

from django.core.management.base import CommandError

from zerver.actions.create_user import do_create_user
from zerver.actions.streams import bulk_add_subscriptions
from zerver.lib.experiment_config import iter_workspaces, load_fixture
from zerver.lib.management import ZulipBaseCommand
from zerver.lib.streams import ensure_stream
from zerver.models import Realm, UserProfile
from zerver.models.users import get_user_by_delivery_email


class Command(ZulipBaseCommand):
    help = "Provision experiment users/streams from a YAML description."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--realm",
            default="zulip",
            help="Short name of the realm to seed (default: zulip).",
        )
        parser.add_argument(
            "--config",
            default="tools/experiment_fixture.yaml",
            help="Path to the YAML fixture description.",
        )
        parser.add_argument(
            "--password",
            default=None,
            help="Optional override password for all created users.",
        )
        parser.add_argument(
            "--reset-passwords",
            action="store_true",
            help="If provided, reset the password for existing users defined in the YAML.",
        )

    def handle(self, *args, **options) -> None:
        config_path = pathlib.Path(options["config"])
        if not config_path.exists():
            raise CommandError(f"Could not find config file: {config_path}")

        config = load_fixture(config_path)

        realm = Realm.objects.get(string_id=options["realm"])
        default_password = (
            options["password"] or config.get("default_password") or "experiment-pass"
        )

        users_by_email: Dict[str, UserProfile] = {}
        for user_spec in config.get("users", []):
            email = user_spec["email"]
            full_name = user_spec["full_name"]
            password = user_spec.get("password") or default_password
            users_by_email[email] = self.ensure_user(
                realm,
                email,
                full_name,
                password,
                reset_password=options["reset_passwords"],
            )

        workspace_summaries = []
        for workspace in iter_workspaces(config):
            stream_name = workspace["stream_name"]
            stream_description = workspace.get("stream_description", "")
            stream = ensure_stream(
                realm,
                stream_name,
                stream_description=stream_description,
                acting_user=None,
            )

            member_profiles = []
            for member in workspace.get("members", []):
                email = member["email"]
                if email not in users_by_email:
                    raise CommandError(
                        f"User {email} referenced in workspace {workspace['key']} but not defined."
                    )
                member_profiles.append(users_by_email[email])

            if member_profiles:
                bulk_add_subscriptions(
                    realm,
                    [stream],
                    member_profiles,
                    acting_user=None,
                )

            bot_spec = workspace.get("ai_bot")
            if bot_spec:
                self.ensure_bot(
                    realm,
                    bot_spec,
                    owner=member_profiles[0] if member_profiles else None,
                )

            workspace_summaries.append(
                f"{workspace['key']}: stream='{stream_name}', members={len(member_profiles)}"
            )

        for summary in workspace_summaries:
            self.stdout.write(self.style.SUCCESS(summary))

    def ensure_user(
        self,
        realm: Realm,
        email: str,
        full_name: str,
        password: str,
        *,
        reset_password: bool,
    ) -> UserProfile:
        try:
            user = get_user_by_delivery_email(email, realm)
            updated_fields: list[str] = []
            if user.full_name != full_name:
                user.full_name = full_name
                updated_fields.append("full_name")
            if reset_password:
                user.set_password(password)
                updated_fields.append("password")
            if updated_fields:
                user.save(update_fields=updated_fields)
            return user
        except UserProfile.DoesNotExist:
            return do_create_user(
                email,
                password,
                realm,
                full_name,
                acting_user=None,
            )

    def ensure_bot(
        self,
        realm: Realm,
        bot_spec: Dict[str, str],
        owner: UserProfile | None,
    ) -> UserProfile:
        email = bot_spec["email"]
        full_name = bot_spec["full_name"]
        try:
            return get_user_by_delivery_email(email, realm)
        except UserProfile.DoesNotExist:
            return do_create_user(
                email=email,
                password=None,
                realm=realm,
                full_name=full_name,
                bot_type=UserProfile.BOT_TYPE_NORMAL,
                bot_owner=owner,
                acting_user=owner,
            )
