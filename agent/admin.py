from django.contrib import admin

from agent.models import AgentDraft, AgentEvent, AgentExecution, AgentGoal, AgentRun


@admin.register(AgentGoal)
class AgentGoalAdmin(admin.ModelAdmin):
    list_display = ("title", "owner", "organization", "state", "daily", "next_run_at")
    list_filter = ("state", "daily")


@admin.register(AgentRun)
class AgentRunAdmin(admin.ModelAdmin):
    list_display = ("id", "goal", "status", "model", "created_at", "finished_at")
    readonly_fields = tuple(field.name for field in AgentRun._meta.fields)


admin.site.register((AgentDraft, AgentEvent, AgentExecution))
