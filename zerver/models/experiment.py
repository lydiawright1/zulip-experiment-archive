from django.db import models

from zerver.models.users import UserProfile


class ExperimentScratchpad(models.Model):
    user = models.ForeignKey(UserProfile, on_delete=models.CASCADE)
    workspace_key = models.CharField(max_length=40)
    content = models.TextField(blank=True, default="")
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("user", "workspace_key")
        indexes = [
            models.Index(fields=["user", "workspace_key"]),
        ]

    def __str__(self) -> str:
        return f"{self.user} :: {self.workspace_key}"


class ExperimentAIConversation(models.Model):
    user = models.ForeignKey(UserProfile, on_delete=models.CASCADE)
    workspace_key = models.CharField(max_length=40)
    history = models.JSONField(default=list)
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("user", "workspace_key")
        indexes = [
            models.Index(fields=["user", "workspace_key"]),
        ]

    def __str__(self) -> str:
        return f"Conversation<{self.workspace_key}> for {self.user}"


class ExperimentSubmission(models.Model):
    user = models.ForeignKey(UserProfile, on_delete=models.CASCADE)
    workspace_key = models.CharField(max_length=80)
    individual_choice = models.CharField(max_length=20, blank=True, default="")
    individual_submitted_at = models.DateTimeField(null=True, blank=True)
    team_ready = models.BooleanField(default=False)
    team_ready_at = models.DateTimeField(null=True, blank=True)
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("user", "workspace_key")
        indexes = [
            models.Index(fields=["user", "workspace_key"]),
        ]

    def __str__(self) -> str:
        return f"Submission<{self.workspace_key}> for {self.user}"


class ExperimentTeamSubmission(models.Model):
    workspace_key = models.CharField(max_length=80, unique=True)
    team_answer = models.CharField(max_length=20)
    submitted_at = models.DateTimeField(auto_now_add=True)
    submitted_by_emails = models.JSONField(default=list)

    def __str__(self) -> str:
        return f"TeamSubmission<{self.workspace_key}>"


class ExperimentSubmissionEvent(models.Model):
    user = models.ForeignKey(UserProfile, on_delete=models.CASCADE)
    workspace_key = models.CharField(max_length=80)
    event_type = models.CharField(max_length=40)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["workspace_key", "created_at"]),
            models.Index(fields=["user", "workspace_key", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"SubmissionEvent<{self.event_type}> for {self.user}"


class ExperimentTeamReaction(models.Model):
    user = models.ForeignKey(UserProfile, on_delete=models.CASCADE)
    workspace_key = models.CharField(max_length=80)
    message_id = models.BigIntegerField()
    emoji = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "workspace_key", "message_id", "emoji")
        indexes = [
            models.Index(fields=["workspace_key", "message_id"]),
            models.Index(fields=["user", "workspace_key"]),
        ]

    def __str__(self) -> str:
        return f"Reaction<{self.emoji}> for {self.message_id}"


class ExperimentTeamReply(models.Model):
    user = models.ForeignKey(UserProfile, on_delete=models.CASCADE)
    workspace_key = models.CharField(max_length=80)
    message_id = models.BigIntegerField()
    parent_message_id = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("workspace_key", "message_id")
        indexes = [
            models.Index(fields=["workspace_key", "message_id"]),
            models.Index(fields=["workspace_key", "parent_message_id"]),
        ]

    def __str__(self) -> str:
        return f"Reply<{self.message_id}->{self.parent_message_id}>"
