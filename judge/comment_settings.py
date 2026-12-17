from django import forms
from django.contrib.contenttypes.models import ContentType
from django.utils.translation import gettext_lazy as _

from judge.models import CommentLock
from judge.widgets import Select2Widget


class CommentSettingsForm(forms.ModelForm):
    comment_mode = forms.ChoiceField(
        label=_("Comments"),
        choices=[("enabled", _("Enabled")), *CommentLock.Mode.choices],
        initial="enabled",
        required=False,
        widget=Select2Widget(),
        help_text=_(
            "Read-only keeps existing comments visible without allowing changes or votes. "
            "Disabled hides the discussion until you reopen it."
        ),
    )

    class Media:
        js = ("widgets/field_help.js",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        mode = self.fields["comment_mode"]
        # Older submissions can omit the field, but Select2 should never offer
        # a blank fourth option or a clear button.
        mode.widget.is_required = True
        if "use_clarifications" in self.fields:
            mode.label = _("Page comments")
            mode.help_text = _(
                "Applies to everyone on the contest page, including visitors who have not joined. "
                "Read-only keeps existing comments visible. Disabled hides them."
            )
            restriction = self.fields["use_clarifications"]
            restriction.label = _("Mute participants")
            restriction.help_text = _(
                "While participating, users cannot access chat or post comments anywhere on the site. "
                "Contest problems show clarifications instead of comments."
            )
        if self.instance.pk:
            content_type = ContentType.objects.get_for_model(self.instance)
            self.initial["comment_mode"] = (
                CommentLock.mode_for(content_type.pk, self.instance.pk) or "enabled"
            )

    def _save_m2m(self):
        # Called after the object has a primary key, including commit=False forms.
        super()._save_m2m()
        mode = self.cleaned_data.get("comment_mode")
        if not mode or "comment_mode" not in self.changed_data:
            return
        target = {
            "content_type": ContentType.objects.get_for_model(self.instance),
            "object_id": self.instance.pk,
        }
        if mode == "enabled":
            CommentLock.objects.filter(**target).delete()
        else:
            CommentLock.objects.update_or_create(**target, defaults={"mode": mode})
