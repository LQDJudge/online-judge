from django.contrib.contenttypes.models import ContentType

from jinja2 import pass_context

from judge.models.comment import disabled_comment_targets, get_visible_comment_count

from . import registry


@registry.function
@pass_context
def comment_count(context, obj):
    content_type = ContentType.objects.get_for_model(obj)
    request = context["request"]
    # Reuse the same set across every card in this request.
    if not hasattr(request, "_disabled_comment_targets"):
        request._disabled_comment_targets = {}
    targets = request._disabled_comment_targets
    if content_type.id not in targets:
        targets[content_type.id] = disabled_comment_targets(content_type.id)
    if obj.pk in targets[content_type.id]:
        return None
    return get_visible_comment_count(content_type.id, obj.pk)


@registry.function
def get_content_type_id(obj):
    """Get the ContentType ID for an object, used for AJAX comment loading."""
    content_type = ContentType.objects.get_for_model(obj)
    return content_type.id
