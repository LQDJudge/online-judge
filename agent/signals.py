from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from agent.models import AgentEvent, AgentRun
from agent.realtime import after_commit_status, enabled, publish_event


@receiver(post_save, sender=AgentEvent, dispatch_uid="agent_publish_event")
def agent_event_saved(sender, instance, created, **kwargs):
    if created and enabled():
        transaction.on_commit(lambda: publish_event(instance))


@receiver(post_save, sender=AgentRun, dispatch_uid="agent_publish_run_status")
def agent_run_saved(sender, instance, created, update_fields=None, **kwargs):
    if created or update_fields is None or "status" in update_fields:
        after_commit_status(instance.id)
