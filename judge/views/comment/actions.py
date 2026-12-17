import json

from django.conf import settings
from django.contrib.auth.context_processors import PermWrapper
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotFound,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from reversion import revisions

from judge.models import (
    Comment,
    CommentLock,
    CommentVote,
    Problem,
    Contest,
    BlogPost,
    OrganizationModerationLog,
)
from judge.models.problem import Solution
from judge.models.problem_review import ProblemReviewRun
from judge.models.notification import Notification, NotificationCategory
from judge.models.comment import (
    get_user_vote_on_comment,
    get_visible_comment_count,
    get_visible_top_level_comment_count,
    mute_comment_author,
)
from judge.models.profile import Profile
from judge.tasks.omni_moderation import enqueue_omni, record_omni_pending
from judge.auto_review.comment_notify import notify_review_comment
from judge.utils.contribution import is_content_public
from judge.utils.community import can_use_community_features
from judge.utils.ratelimit import ratelimit
from judge.utils.voting import can_user_access_votable, decrypt_vote_token
from judge.views.comment.forms import CommentForm
from judge.views.comment.mixins import comments_hidden, is_comment_locked
from judge.views.comment.utils import (
    get_html_link_notification,
    add_mention_notifications,
)


@ratelimit(key="user", rate=settings.RL_VOTE)
@login_required
def vote_comment(request, delta):
    if abs(delta) != 1:
        return HttpResponseBadRequest(
            _("Messing around, are we?"), content_type="text/plain"
        )

    if request.method != "POST":
        return HttpResponseForbidden()

    if "token" not in request.POST:
        return HttpResponseBadRequest()

    if not can_use_community_features(request.user, request.profile):
        return HttpResponseBadRequest(
            _("You must solve at least one problem before you can vote."),
            content_type="text/plain",
        )

    comment_id = decrypt_vote_token(request.profile, "comment", request.POST["token"])
    if comment_id is None:
        return HttpResponseBadRequest()

    try:
        comment = Comment.objects.select_related("content_type").get(
            id=comment_id, hidden=False
        )
    except Comment.DoesNotExist:
        raise Http404()

    if CommentLock.mode_for(comment.content_type_id, comment.object_id):
        return HttpResponseForbidden(_("Comments are disabled on this page."))

    if not can_user_access_votable(request.user, comment.linked_object):
        raise Http404()

    # Prevent self-voting
    if comment.author_id == request.profile.id:
        return HttpResponseBadRequest(
            _("You cannot vote on your own comment."),
            content_type="text/plain",
        )

    vote = CommentVote()
    vote.comment_id = comment_id
    vote.voter = request.profile
    vote.score = delta

    try:
        vote.save()
    except IntegrityError:
        try:
            vote = CommentVote.objects.get(comment_id=comment_id, voter=request.profile)
        except CommentVote.DoesNotExist:
            raise Http404()
        if -vote.score != delta:
            return HttpResponseBadRequest(
                _("You already voted."), content_type="text/plain"
            )
        vote.delete()
        Comment.objects.filter(id=comment_id).update(score=F("score") - vote.score)
        _update_contribution_for_comment_vote(comment_id, -vote.score)
    else:
        Comment.objects.filter(id=comment_id).update(score=F("score") + delta)
        _update_contribution_for_comment_vote(comment_id, delta)

    # Dirty comment cache since we updated score via QuerySet.update()
    Comment.dirty_cache(comment_id)
    get_user_vote_on_comment.dirty(request.profile.id, comment_id)
    Comment.dirty_list_cache(
        comment.content_type_id, comment.object_id, comment.parent_id
    )
    return HttpResponse("success", content_type="text/plain")


def upvote_comment(request):
    return vote_comment(request, 1)


def downvote_comment(request):
    return vote_comment(request, -1)


def _can_hide_comment(request, comment):
    """
    Check if user can hide this comment.
    Returns True if user has permission or is author of the content.
    """
    # Global permission to hide any comment
    if request.user.has_perm("judge.change_comment"):
        return True

    if not request.user.is_authenticated:
        return False

    profile = request.profile

    # Check if user is author of the content the comment is on
    content_type = comment.content_type
    object_id = comment.object_id

    # BlogPost authors
    if content_type.model == "blogpost":
        try:
            blog = BlogPost.objects.get(id=object_id)
            if blog.authors.filter(id=profile.id).exists():
                return True
        except BlogPost.DoesNotExist:
            pass

    # Problem authors
    elif content_type.model == "problem":
        try:
            problem = Problem.objects.get(id=object_id)
            if problem.authors.filter(id=profile.id).exists():
                return True
        except Problem.DoesNotExist:
            pass

    # Contest authors
    elif content_type.model == "contest":
        try:
            contest = Contest.objects.get(id=object_id)
            if contest.authors.filter(id=profile.id).exists():
                return True
        except Contest.DoesNotExist:
            pass

    # Solution authors
    elif content_type.model == "solution":
        try:
            solution = Solution.objects.get(id=object_id)
            if solution.authors.filter(id=profile.id).exists():
                return True
        except Solution.DoesNotExist:
            pass

    # ProblemReviewRun: authors/curators of the underlying problem may
    # moderate the review-thread comments on their own problem. Without
    # this branch, only global judge.change_comment holders could hide.
    elif content_type.model == "problemreviewrun":
        try:
            run = ProblemReviewRun.objects.select_related("problem").get(id=object_id)
            if run.problem.is_editor(profile):
                return True
        except ProblemReviewRun.DoesNotExist:
            pass

    return False


def _can_mute_comment_temporarily(user):
    return user.has_perm("judge.change_comment")


def _can_mute_comment_permanently(user):
    return user.is_superuser


def _can_mute_comment(user):
    return _can_mute_comment_temporarily(user) or _can_mute_comment_permanently(user)


@require_POST
def comment_hide(request):
    try:
        comment_id = int(request.POST["id"])
    except ValueError:
        return HttpResponseBadRequest()

    comment = get_object_or_404(Comment, id=comment_id)

    if comments_hidden(
        request, CommentLock.mode_for(comment.content_type_id, comment.object_id)
    ):
        raise Http404
    if not _can_hide_comment(request, comment):
        raise PermissionDenied()

    # Get IDs of all comments being hidden before the update
    hidden_comment_ids = list(
        comment.get_descendants(include_self=True).values_list("id", flat=True)
    )
    comment.get_descendants(include_self=True).update(hidden=True)

    # Dirty comment count caches
    get_visible_comment_count.dirty(comment.content_type_id, comment.object_id)
    get_visible_top_level_comment_count.dirty(
        comment.content_type_id, comment.object_id
    )

    # Dirty individual comment caches
    Comment.dirty_cache(*hidden_comment_ids)

    # Dirty list caches
    Comment.dirty_list_cache(
        comment.content_type_id, comment.object_id, comment.parent_id
    )

    # Log moderation action if comment is on an organization blog post
    blog_content_type = ContentType.objects.get_for_model(BlogPost)
    if comment.content_type == blog_content_type:
        try:
            blog = BlogPost.objects.get(id=comment.object_id)
            if blog.is_organization_private:
                for org in blog.organizations.all():
                    OrganizationModerationLog.log_action(
                        organization=org,
                        content_object=comment,
                        action="hide_comment",
                        moderator=request.profile,
                    )
        except BlogPost.DoesNotExist:
            pass

    return HttpResponse("ok")


@require_POST
def comment_mute(request):
    if not request.user.is_authenticated:
        return HttpResponseBadRequest()

    if not _can_mute_comment(request.user):
        raise PermissionDenied()

    try:
        comment_id = int(request.POST["id"])
    except (KeyError, ValueError):
        return HttpResponseBadRequest()

    comment = get_object_or_404(Comment.objects.select_related("author"), id=comment_id)

    if comment.author_id == request.profile.id:
        return HttpResponseBadRequest()

    mute_type = request.POST.get("mute_type", "").strip()
    if not mute_type:
        mute_type = (
            "permanent" if _can_mute_comment_permanently(request.user) else "temporary"
        )

    if mute_type == "temporary":
        if not _can_mute_comment_temporarily(request.user):
            raise PermissionDenied()
    elif mute_type == "permanent":
        if not _can_mute_comment_permanently(request.user):
            raise PermissionDenied()
    else:
        return HttpResponseBadRequest()

    reason = request.POST.get("reason", "").strip()
    if (
        not reason
        and mute_type == "temporary"
        and not _can_mute_comment_permanently(request.user)
    ):
        return JsonResponse({"error": _("Reason is required.")}, status=400)

    with revisions.create_revision():
        revisions.set_comment(_("Mute chat") + ": " + comment.body)
        revisions.set_user(request.user)
        mute_comment_author(
            comment,
            moderator=request.profile,
            reason=reason,
            mute_type=mute_type,
        )

    return JsonResponse({"mute": "done"})


@ratelimit(key="user", rate=settings.RL_COMMENT)
@login_required
@require_POST
def post_comment(request):
    """
    Endpoint for posting a comment via AJAX.

    Expected POST parameters:
    - parent: ID of parent comment (optional)
    - content_type_id: ContentType ID of the object being commented on
    - object_id: ID of the object being commented on
    - body: Comment text content
    """
    if is_comment_locked(request):
        return HttpResponseForbidden(_("Comments are not allowed during this contest"))

    if request.profile.mute:
        return HttpResponseBadRequest(_("You are muted and cannot comment."))

    if not can_use_community_features(request.user, request.profile):
        return HttpResponseBadRequest(
            _("You need to solve at least one problem before commenting")
        )

    parent = request.POST.get("parent")
    content_type_id = request.POST.get("content_type_id")
    object_id = request.POST.get("object_id")

    try:
        content_type = ContentType.objects.get(id=int(content_type_id))
        object_id = int(object_id)
    except (ValueError, ContentType.DoesNotExist):
        return HttpResponseBadRequest("Invalid content type or object ID")

    try:
        model_class = content_type.model_class()
        target_object = model_class.objects.get(id=object_id)
    except model_class.DoesNotExist:
        return HttpResponseBadRequest("Target object does not exist")

    if CommentLock.mode_for(content_type.pk, object_id):
        return HttpResponseForbidden(_("Comments are disabled on this page."))

    # Per-content-type write access. ProblemReviewRun threads are private
    # author/admin discussions: only editors of the underlying problem may
    # post. Without this check any authenticated user (who has solved >=1
    # problem) could POST comments into any review thread by crafting the
    # content_type_id + object_id parameters. Other content types here
    # (Problem/Contest/BlogPost/Solution) are themselves publicly visible
    # to anyone who can reach a comment form, so their existing implicit
    # "if you can see the form, you can comment" model is acceptable.
    if content_type.model == "problemreviewrun":
        if not target_object.problem.is_editable_by(request.user):
            return HttpResponseForbidden()

    if parent:
        try:
            parent = int(parent)
            if not Comment.objects.filter(
                content_type=content_type, object_id=object_id, hidden=False, id=parent
            ).exists():
                return HttpResponseNotFound("Parent comment not found")
        except ValueError:
            return HttpResponseBadRequest("Invalid parent comment ID")

    form = CommentForm(request, request.POST)
    if not form.is_valid():
        errors = {}
        for field, error_list in form.errors.items():
            errors[field] = [str(error) for error in error_list]
        return HttpResponseBadRequest(
            json.dumps(errors), content_type="application/json"
        )

    # Save the comment
    comment = form.save(commit=False)
    comment.author = request.profile
    comment.content_type = content_type
    comment.object_id = object_id

    with revisions.create_revision():
        revisions.set_user(request.user)
        revisions.set_comment(_("Posted comment"))
        comment.save()
        pending_omni = record_omni_pending("comment", comment)

    if pending_omni:
        transaction.on_commit(lambda: enqueue_omni("comment", comment.pk, comment.body))

    comment_notif_link = get_html_link_notification(comment)

    # Notify parent comment author if replying
    if comment.parent and comment.parent.author != comment.author:
        Notification.objects.bulk_create_notifications(
            user_ids=[comment.parent.author_id],
            category=NotificationCategory.REPLY,
            html_link=comment_notif_link,
            author=comment.author,
        )

    # Notify page authors if applicable
    if hasattr(target_object, "authors"):
        page_authors = list(target_object.authors.values_list("id", flat=True))
        # Exclude parent comment author to avoid duplicate notification
        if comment.parent and comment.parent.author_id in page_authors:
            page_authors.remove(comment.parent.author_id)
        Notification.objects.bulk_create_notifications(
            user_ids=page_authors,
            category=NotificationCategory.COMMENT,
            html_link=comment_notif_link,
            author=comment.author,
        )

    add_mention_notifications(comment)

    # Review threads are anchored to a Problem/Contest review run, which has no
    # `.authors`, so the page-authors branch above skips them. Notify the
    # review audience (superusers + the item's authors/curators) explicitly.
    # No-op for non-review targets.
    notify_review_comment(comment, target_object, comment_notif_link)

    # Note: save() override in Comment model also dirties cache on new comments,
    # but we keep this explicit call for clarity
    get_visible_comment_count.dirty(comment.content_type_id, comment.object_id)
    get_visible_top_level_comment_count.dirty(
        comment.content_type_id, comment.object_id
    )

    # Refresh comment to get cached properties
    comment = Comment(id=comment.id)
    # Set vote_score for template (new comment has no votes yet)
    comment.vote_score = 0

    response = render(
        request,
        "comments/content.html",
        {
            "comment": comment,
            "profile": request.profile,
            "vote_hide_threshold": settings.DMOJ_COMMENT_VOTE_HIDE_THRESHOLD,
            "perms": PermWrapper(request.user),
        },
    )
    response["X-Comment-Count"] = str(
        get_visible_comment_count(comment.content_type_id, comment.object_id)
    )
    return response


def _update_contribution_for_comment_vote(comment_id, delta):
    """Update contribution_points for the comment author based on vote delta."""
    try:
        comment = Comment.objects.get(id=comment_id)
    except Comment.DoesNotExist:
        return

    if not comment.author_id:
        return

    if not is_content_public(comment.content_type, comment.object_id):
        return

    Profile.objects.filter(id=comment.author_id).update(
        contribution_points=F("contribution_points") + delta
    )
    Profile.dirty_cache(comment.author_id)
