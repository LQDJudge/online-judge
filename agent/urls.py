from django.urls import path

from agent import views

app_name = "agent"
urlpatterns = [
    path("", views.index, name="index"),
    path("api/problems/search/", views.problem_search_api, name="problem_search"),
    path(
        "api/problems/semantic/",
        views.semantic_search_api,
        name="semantic_search",
    ),
    path("schedules/", views.schedules, name="schedules"),
    path("drafts/", views.drafts, name="drafts"),
    path("api/my-files/", views.my_files, name="my_files"),
    path(
        "attachment/<uuid:attachment_id>/", views.attachment_download, name="attachment"
    ),
    path("chat/new/", views.new_thread, name="new_thread"),
    path("chat/<int:goal_id>/", views.chat_detail, name="chat"),
    path("chat/<int:goal_id>/grant/", views.event_grant, name="grant"),
    path("chat/<int:goal_id>/send/", views.chat_send, name="send"),
    path("chat/<int:goal_id>/settings/", views.thread_settings, name="thread_settings"),
    path("chat/<int:goal_id>/delete/", views.delete_thread, name="delete_thread"),
    path(
        "goal/<int:goal_id>/judging-budget/",
        views.approve_judging_budget,
        name="judging_budget",
    ),
    path("goal/<int:goal_id>/", views.goal_detail, name="goal"),
    path("goal/<int:goal_id>/action/", views.goal_action, name="action"),
    path("run/<uuid:run_id>/events/", views.run_events, name="events"),
    path("run/<uuid:run_id>/cancel/", views.cancel_run, name="cancel"),
]
