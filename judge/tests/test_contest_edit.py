"""
Tests for the unified /contest/<key>/edit page.

Covers the fixes layered on the standalone-edit feature branch:
  1. ContestEdit.dispatch returns 403 (not 500) for non-editors hitting
     org-private contests they cannot view.
  2. ContestEdit.post is atomic — row-formset deletions/saves roll back
     when the main form fails validation.
  3. ContestEditForm `is_visible` scoped/unscoped rule + clean() validator.
  4. Sidebar Admin tab is gated by is_superuser, not the broader
     `change_contest` perm.
  5. Old org-edit and course-edit URLs redirect to the new standalone page.
  6. is_organization_private auto-syncs on M2M signal (sanity check —
     this isn't new behavior but it underpins the form correctness).
"""

from unittest.mock import patch

from django.contrib.auth.models import Group, Permission, User
from django.forms import modelform_factory
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from bs4 import BeautifulSoup

from judge.admin.contest import ContestProblemInlineForm
from judge.content_mutation import publication_confirmation_token
from judge.forms import CONTEST_EDIT_FIELD_SECTIONS, ContestEditForm
from judge.models import (
    Contest,
    ContestPublicRequest,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    Course,
    Language,
    Organization,
    Problem,
    ProblemGroup,
    Profile,
    Submission,
)
from judge.models.course import CourseContest, CourseRole, RoleInCourse
from judge.views.course import AddCourseContestForm


class ContestEditTestBase(TestCase):
    """Shared fixtures: language, users, contests of all three kinds."""

    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )
        cls.problem_group, _ = ProblemGroup.objects.get_or_create(
            name="test", defaults={"full_name": "Test Group"}
        )

    def _make_problem(self, code):
        return Problem.objects.create(
            code=code,
            name=f"Problem {code}",
            group=self.problem_group,
            time_limit=1.0,
            memory_limit=65536,
            points=1.0,
        )

    def _make_user(self, username, *, is_superuser=False):
        user = User.objects.create_user(username=username, password="password123")
        if is_superuser:
            user.is_superuser = True
            user.is_staff = True
            user.save()
        Profile.objects.get_or_create(user=user, defaults={"language": self.language})
        return user

    def _make_contest(self, key, *, author, **kwargs):
        now = timezone.now()
        contest = Contest.objects.create(
            key=key,
            name=f"Contest {key}",
            start_time=kwargs.pop("start_time", now),
            end_time=kwargs.pop("end_time", now + timezone.timedelta(hours=2)),
            **kwargs,
        )
        # These editor tests exercise unlocked contests, including public ones.
        if contest.is_locked and not kwargs.get("is_locked", False):
            contest.is_locked = False
            contest.save(update_fields=["is_locked"])
        contest.authors.add(author.profile)
        contest._author_ids.dirty(contest)
        return contest

    def setUp(self):
        # Author + curator + outsider + superuser
        self.author = self._make_user("author1")
        self.curator = self._make_user("curator1")
        self.outsider = self._make_user("outsider1")
        self.superuser = self._make_user("super1", is_superuser=True)

        # Org with an admin
        self.org_admin = self._make_user("orgadmin1")
        self.org = Organization.objects.create(
            name="Test Org",
            slug="test-org",
            short_name="TO",
            about="org",
            registrant=self.org_admin.profile,
            is_open=True,
        )
        self.org.admins.add(self.org_admin.profile)

        # Course with teacher + student
        self.teacher = self._make_user("teacher1")
        self.student = self._make_user("student1")
        self.course = Course.objects.create(
            name="Test Course",
            slug="test-course",
            about="course",
            is_open=True,
        )
        CourseRole.objects.create(
            course=self.course,
            user=self.teacher.profile,
            role=RoleInCourse.TEACHER,
        )
        CourseRole.objects.create(
            course=self.course,
            user=self.student.profile,
            role=RoleInCourse.STUDENT,
        )

        # Three contests: public/visible, org-private, course-private
        self.public_contest = self._make_contest(
            "publicc", author=self.author, is_visible=True
        )
        self.org_contest = self._make_contest(
            "orgc", author=self.author, is_visible=True
        )
        self.org_contest.organizations.add(self.org)
        self.org_contest._curator_ids.dirty(self.org_contest)

        self.course_contest = self._make_contest(
            "coursec", author=self.author, is_visible=True, is_in_course=True
        )
        CourseContest.objects.create(
            course=self.course,
            contest=self.course_contest,
            order=1,
            points=0,
        )

    def _refresh_contest(self, contest):
        contest._author_ids.dirty(contest)
        contest._curator_ids.dirty(contest)
        return Contest.objects.get(pk=contest.pk)

    def _make_submission(self, problem, *, user=None, points=100, result="AC"):
        return Submission.objects.create(
            user=(user or self.author).profile,
            problem=problem,
            language=self.language,
            status="D",
            result=result,
            points=points,
            case_points=points,
            case_total=100,
            time=0.1,
            memory=1024,
        )

    def _contest_edit_post_data(self, contest, row_data):
        post = {
            "key": contest.key,
            "name": contest.name,
            "authors": [str(p.id) for p in contest.authors.all()],
            "curators": [],
            "testers": [],
            "start_time": contest.start_time.isoformat(),
            "end_time": contest.end_time.isoformat(),
            "format_name": contest.format_name,
            "format_config": "{}",
            "is_visible": "on" if contest.is_visible else "",
            "scoreboard_visibility": contest.scoreboard_visibility,
            "points_precision": str(contest.points_precision),
            "description": contest.description or "",
            "organizations": [str(o.id) for o in contest.organizations.all()],
            "private_contestants": [],
            "view_contest_scoreboard": [],
            "rows-TOTAL_FORMS": str(len(row_data)),
            "rows-INITIAL_FORMS": str(
                sum(1 for row in row_data if row.get("id") is not None)
            ),
            "rows-MIN_NUM_FORMS": "0",
            "rows-MAX_NUM_FORMS": "1000",
        }
        for index, row in enumerate(row_data):
            prefix = f"rows-{index}"
            post.update(
                {
                    f"{prefix}-id": str(row.get("id") or ""),
                    f"{prefix}-order": str(row.get("order", index + 1)),
                    f"{prefix}-problem": str(row.get("problem_id") or ""),
                    f"{prefix}-quiz": str(row.get("quiz_id") or ""),
                    f"{prefix}-points": str(row.get("points", 100)),
                    f"{prefix}-max_submissions": str(row.get("max_submissions", 0)),
                    f"{prefix}-hidden_subtasks": row.get("hidden_subtasks", ""),
                }
            )
            for checkbox in (
                "partial",
                "is_pretested",
                "is_result_hidden",
                "show_testcases",
            ):
                if row.get(checkbox):
                    post[f"{prefix}-{checkbox}"] = "on"
            if row.get("DELETE"):
                post[f"{prefix}-DELETE"] = "on"
        return post

    def _contest_edit_form(self, contest, user, **post_overrides):
        post = {
            "key": contest.key,
            "name": contest.name,
            "authors": [str(p.id) for p in contest.authors.all()],
            "curators": [],
            "testers": [],
            "start_time": contest.start_time.isoformat(),
            "end_time": contest.end_time.isoformat(),
            "format_name": contest.format_name,
            "format_config": "{}",
            "is_visible": "on" if contest.is_visible else "",
            "scoreboard_visibility": contest.scoreboard_visibility,
            "points_precision": str(contest.points_precision),
            "description": contest.description or "",
            "organizations": [str(o.id) for o in contest.organizations.all()],
            "private_contestants": [],
            "view_contest_scoreboard": [],
        }
        post.update(post_overrides)
        return ContestEditForm(data=post, instance=contest, user=user)


@override_settings(LANGUAGE_CODE="en")
class ContestEditCoordinatorControlsTests(ContestEditTestBase):
    def test_contest_locked_after_opening_editor_rejects_save(self):
        contest = self._make_contest("lockbeforesave", author=self.author)
        self.client.force_login(self.author)
        url = reverse("contest_edit", args=[contest.key])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["form"].fields["name"].disabled)
        data = self._contest_edit_post_data(contest, [])
        data["name"] = "Unsaved author changes"

        # Another account locks the contest while this editor is still open.
        Contest.objects.filter(pk=contest.pk).update(is_locked=True)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 403)
        self.assertContains(
            response,
            "This content is locked. Contact a superuser to request an edit.",
            status_code=403,
        )
        contest.refresh_from_db()
        self.assertTrue(contest.is_locked)
        self.assertNotEqual(contest.name, data["name"])
        self.assertFalse(contest.contest_problems.exists())

    def test_locked_contest_content_stays_readable_without_edit_controls(self):
        contest = self._make_contest(
            "readonlycontest", author=self.author, is_locked=True
        )
        contest.curators.add(self.curator.profile)
        contest._curator_ids.dirty(contest)
        problem = self._make_problem("readonlyitem")
        ContestProblem.objects.create(
            contest=contest, problem=problem, order=0, points=100
        )
        url = reverse("contest_edit", args=[contest.key])
        for user in (self.author, self.curator):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'href="%s"' % url)
                self.assertContains(
                    response,
                    "This content is locked. Contact a superuser to request an edit.",
                )
                self.assertTrue(
                    all(
                        field.disabled
                        for field in response.context["form"].fields.values()
                    )
                )
                self.assertTrue(
                    all(
                        field.disabled
                        for form in response.context["rows_form"]
                        for field in form.fields.values()
                    )
                )
                soup = BeautifulSoup(response.content, "html.parser")
                self.assertEqual(
                    soup.select_one(".contest-edit-page")["data-readonly"], "1"
                )
                self.assertIsNotNone(
                    soup.select_one(
                        "fieldset.contest-editor-readonly[disabled] .sortable-formset"
                    )
                )
                self.assertIsNotNone(soup.select_one("button[type=submit][disabled]"))
                data = self._contest_edit_post_data(contest, [])
                data["name"] = "Forged edit"
                denied = self.client.post(url, data)
                self.assertEqual(denied.status_code, 403)
                contest.refresh_from_db()
                self.assertNotEqual(contest.name, "Forged edit")
                self.assertEqual(contest.contest_problems.count(), 1)
        self.client.force_login(self.superuser)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["form"].fields["name"].disabled)
        self.assertNotContains(response, 'fieldset class="contest-editor-readonly"')
        self.client.force_login(self.outsider)
        self.assertIn(self.client.get(url).status_code, (403, 404))

    def test_locked_scoped_contests_remain_readable_to_existing_managers(self):
        for contest, user in (
            (self.org_contest, self.org_admin),
            (self.course_contest, self.teacher),
        ):
            with self.subTest(contest=contest.key):
                Contest.objects.filter(pk=contest.pk).update(is_locked=True)
                self.client.force_login(user)
                response = self.client.get(reverse("contest_edit", args=[contest.key]))
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].fields["name"].disabled)

    def test_course_contest_creation_saves_comment_mode(self):
        problem = self._make_problem("courseproblem")
        form = AddCourseContestForm(
            data={
                "points": 100,
                "key": "classdiscussion",
                "name": "Course contest",
                "start_time": self.course_contest.start_time.isoformat(),
                "end_time": self.course_contest.end_time.isoformat(),
                "problems": [problem.pk],
                "comment_mode": "read_only",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        contest = form.save(course=self.course, profile=self.teacher.profile)
        self.assertEqual(contest.comment_locks.get().mode, "read_only")

    def test_contest_page_comments_are_independent_of_participant_restrictions(self):
        contest = self._make_contest("discussion", author=self.author, is_visible=True)
        form = self._contest_edit_form(contest, self.author, comment_mode="disabled")
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertFalse(contest.use_clarifications)
        self.assertEqual(contest.comment_locks.get().mode, "disabled")
        self.assertNotContains(
            self.client.get(contest.get_absolute_url()), 'id="comments"'
        )
        form = self._contest_edit_form(
            contest, self.author, comment_mode="enabled", use_clarifications="on"
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertTrue(contest.use_clarifications)
        self.assertFalse(contest.comment_locks.exists())
        self.assertContains(
            self.client.get(contest.get_absolute_url()), 'id="comments"'
        )

    def test_settings_controls_and_accessible_compact_field_help(self):
        self.client.force_login(self.superuser)
        response = self.client.get(
            reverse("contest_edit", args=[self.public_contest.key])
        )
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, "html.parser")
        self.assertFalse(soup.select(".contest-settings-grid"))
        self.assertEqual(
            [
                [field["id"] for field in row.select(".form-row")]
                for row in soup.select(".contest-inline-fields")
            ],
            [
                ["is_visible-field", "is_locked-field"],
                ["comment_mode-field", "use_clarifications-field"],
                ["public_scoreboard-field", "scoreboard_visibility-field"],
                ["hide_problem_tags-field", "run_pretests_only-field"],
                ["points_precision-field", "rate_limit-field"],
            ],
        )
        mode = soup.select_one("#comment_mode-field select.django-select2")
        self.assertEqual(
            [o["value"] for o in mode.select("option")],
            ["enabled", "read_only", "disabled"],
        )
        self.assertEqual(mode["data-allow-clear"], "false")
        self.assertIn(
            "Page comments",
            soup.select_one("#comment_mode-field label").get_text(),
        )
        self.assertIn(
            "Mute participants",
            soup.select_one("#use_clarifications-field label").get_text(),
        )
        for name in ("is_visible", "is_locked"):
            field = soup.select_one("#%s-field" % name)
            self.assertEqual(
                field.find_previous("h3", class_="section-title").get_text(strip=True),
                "Settings",
            )
        for name in ("format_name", "format_config"):
            field = soup.select_one("#%s-field" % name)
            self.assertEqual(
                field.find_previous("h3", class_="section-title").get_text(strip=True),
                "Format",
            )
        for wrapper in soup.select("[data-field-help]"):
            button = wrapper.select_one("button[type=button]")
            panel = wrapper.select_one(".contest-field-help-panel")
            self.assertTrue(panel.has_attr("hidden"))
            self.assertEqual(button["aria-expanded"], "false")
            self.assertEqual(button["aria-controls"], panel["id"])
            self.assertEqual(button["aria-describedby"], panel["id"])
            self.assertTrue(button["aria-label"].startswith("Help for "))
            self.assertIsNone(button.find_parent("label"))
        self.assertIsNotNone(
            soup.select_one("#run_pretests_only-field [data-field-help]")
        )
        self.assertFalse(soup.select(".form-help"))
        config_button = soup.select_one("#format_name-field .config-toggle-btn")
        self.assertIsNotNone(config_button)
        self.assertIsNone(config_button.find_parent(class_="contest-field-help-panel"))

    def test_visibility_and_lock_controls_are_superuser_only(self):
        contest = self._make_contest("controls", author=self.author)
        url = reverse("contest_edit", args=[contest.key])
        self.client.force_login(self.superuser)
        for visible in (False, True):
            Contest.objects.filter(pk=contest.pk).update(is_visible=visible)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.context["form"].fields["is_visible"].disabled)
            self.assertIn("is_locked", response.context["form"].fields)
            self.assertContains(response, 'name="is_locked"')
        Contest.objects.filter(pk=contest.pk).update(is_visible=False)
        self.client.force_login(self.author)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].fields["is_visible"].disabled)
        self.assertNotIn("is_locked", response.context["form"].fields)
        self.assertNotContains(response, 'name="is_locked"')

    def test_superuser_can_lock_and_unlock_private_contest(self):
        contest = self._make_contest("lockcontrols", author=self.author)
        self.client.force_login(self.superuser)
        for locked in (True, False):
            data = self._contest_edit_post_data(contest, [])
            data["is_locked"] = "on" if locked else ""
            response = self.client.post(
                reverse("contest_edit", args=[contest.key]), data
            )
            self.assertEqual(response.status_code, 302)
            contest.refresh_from_db()
            self.assertEqual(contest.is_locked, locked)
            self.assertFalse(contest.is_visible)

    def test_direct_publication_is_audited_and_locks_only_contest(self):
        contest = self._make_contest("publishcontrols", author=self.author)
        problem = self._make_problem("notpublished")
        ContestProblem.objects.create(
            contest=contest, problem=problem, order=0, points=100
        )
        pending = ContestPublicRequest.objects.create(
            contest=contest, requested_by=self.author.profile
        )
        self.client.force_login(self.superuser)
        data = self._contest_edit_post_data(
            contest,
            [
                {
                    "id": contest.contest_problems.get().pk,
                    "problem_id": problem.pk,
                    "order": 0,
                }
            ],
        )
        data["is_visible"] = "on"
        data["confirm_withdraw_publication"] = "1"
        data["publication_confirmation_token"] = publication_confirmation_token(pending)
        response = self.client.post(reverse("contest_edit", args=[contest.key]), data)
        self.assertEqual(response.status_code, 302)
        contest.refresh_from_db()
        pending.refresh_from_db()
        problem.refresh_from_db()
        self.assertTrue(contest.is_visible)
        self.assertTrue(contest.is_locked)
        self.assertFalse(problem.is_public)
        self.assertEqual(pending.status, ContestPublicRequest.APPROVED)
        # Deliberately unlocking an already-public contest must persist.
        data["is_locked"] = ""
        response = self.client.post(reverse("contest_edit", args=[contest.key]), data)
        self.assertEqual(response.status_code, 302)
        contest.refresh_from_db()
        self.assertFalse(contest.is_locked)
        data["is_visible"] = ""
        response = self.client.post(reverse("contest_edit", args=[contest.key]), data)
        self.assertEqual(response.status_code, 302)
        contest.refresh_from_db()
        self.assertFalse(contest.is_visible)

    def test_regular_author_cannot_forge_visibility_or_lock(self):
        contest = self._make_contest("forgedcontrols", author=self.author)
        self.client.force_login(self.author)
        data = self._contest_edit_post_data(contest, [])
        data.update(is_visible="on", is_locked="on")
        response = self.client.post(reverse("contest_edit", args=[contest.key]), data)
        self.assertEqual(response.status_code, 302)
        contest.refresh_from_db()
        self.assertFalse(contest.is_visible)
        self.assertFalse(contest.is_locked)


class ContestEditPermissionTests(ContestEditTestBase):
    def test_anonymous_redirected_to_login(self):
        url = reverse("contest_edit", args=[self.public_contest.key])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/accounts/login/", resp.url)

    def test_author_can_enable_and_disable_end_attempt_on_leave(self):
        contest = self.public_contest
        self.client.force_login(self.author)
        url = reverse("contest_edit", args=[contest.key])
        self.assertContains(
            self.client.get(url), 'id="id_end_attempt_on_leave_helptext"'
        )
        data = self._contest_edit_post_data(contest, [])
        data["end_attempt_on_leave"] = "on"
        self.assertEqual(self.client.post(url, data).status_code, 302)
        contest.refresh_from_db()
        self.assertTrue(contest.end_attempt_on_leave)
        del data["end_attempt_on_leave"]
        self.assertEqual(self.client.post(url, data).status_code, 302)
        contest.refresh_from_db()
        self.assertFalse(contest.end_attempt_on_leave)

    def test_author_can_edit_own_contest(self):
        self.client.force_login(self.author)
        resp = self.client.get(reverse("contest_edit", args=[self.public_contest.key]))
        self.assertEqual(resp.status_code, 200)

    def test_curator_can_edit(self):
        self.public_contest.curators.add(self.curator.profile)
        self._refresh_contest(self.public_contest)
        self.client.force_login(self.curator)
        resp = self.client.get(reverse("contest_edit", args=[self.public_contest.key]))
        self.assertEqual(resp.status_code, 200)

    def test_org_admin_can_edit_org_contest(self):
        self.client.force_login(self.org_admin)
        resp = self.client.get(reverse("contest_edit", args=[self.org_contest.key]))
        self.assertEqual(resp.status_code, 200)

    def test_course_teacher_can_edit_course_contest(self):
        self.client.force_login(self.teacher)
        resp = self.client.get(reverse("contest_edit", args=[self.course_contest.key]))
        self.assertEqual(resp.status_code, 200)

    def test_course_student_denied_on_course_contest(self):
        self.client.force_login(self.student)
        resp = self.client.get(reverse("contest_edit", args=[self.course_contest.key]))
        self.assertEqual(resp.status_code, 403)

    def test_outsider_denied_on_public_contest(self):
        self.client.force_login(self.outsider)
        resp = self.client.get(reverse("contest_edit", args=[self.public_contest.key]))
        self.assertEqual(resp.status_code, 403)

    def test_outsider_denied_on_org_private_returns_403_not_500(self):
        """Bug #1 regression test: PrivateContestError must be caught."""
        self.client.force_login(self.outsider)
        resp = self.client.get(reverse("contest_edit", args=[self.org_contest.key]))
        # Pre-fix this returned 500 with PrivateContestError stack trace.
        self.assertEqual(resp.status_code, 403)

    def test_superuser_can_edit_any_contest(self):
        self.client.force_login(self.superuser)
        for contest in (self.public_contest, self.org_contest, self.course_contest):
            resp = self.client.get(reverse("contest_edit", args=[contest.key]))
            self.assertEqual(
                resp.status_code, 200, f"superuser denied on {contest.key}"
            )


class ContestEditFormVisibilityTests(ContestEditTestBase):
    """is_visible scoped/unscoped rule from ContestEditForm."""

    def _form(self, contest, user, **post_overrides):
        return self._contest_edit_form(contest, user, **post_overrides)

    def test_visibility_disabled_for_unscoped_hidden_non_superuser(self):
        self.public_contest.is_visible = False
        self.public_contest.save()
        form = self._form(self.public_contest, self.author)
        self.assertTrue(form.fields["is_visible"].disabled)

    def test_visibility_editable_for_unscoped_visible_non_superuser(self):
        # visible+unscoped → editor can demote (field is NOT disabled)
        form = self._form(self.public_contest, self.author)
        self.assertFalse(form.fields["is_visible"].disabled)

    def test_visibility_editable_for_scoped_hidden_non_superuser(self):
        # hidden+scoped (org-private) → editor can promote within scope
        self.org_contest.is_visible = False
        self.org_contest.save()
        form = self._form(self.org_contest, self.author)
        self.assertFalse(form.fields["is_visible"].disabled)

    def test_author_can_toggle_organization_visibility_on_edit_page(self):
        self.org_contest.is_visible = False
        self.org_contest.save(update_fields=["is_visible"])
        self.client.force_login(self.author)
        url = reverse("contest_edit", args=[self.org_contest.key])
        data = self._contest_edit_post_data(self.org_contest, [])
        data["is_visible"] = "on"
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.org_contest.refresh_from_db()
        self.assertTrue(self.org_contest.is_visible)
        self.assertTrue(self.org_contest.is_organization_private)
        data["is_visible"] = ""
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.org_contest.refresh_from_db()
        self.assertFalse(self.org_contest.is_visible)

    def test_replacing_private_contestant_keeps_contest_private_and_unlocked(self):
        contest = self._make_contest(
            "replacescoped", author=self.author, is_visible=True
        )
        contest.private_contestants.add(self.outsider.profile)
        self.client.force_login(self.author)
        data = self._contest_edit_post_data(contest, [])
        data["private_contestants"] = [str(self.curator.profile.pk)]
        response = self.client.post(reverse("contest_edit", args=[contest.key]), data)
        self.assertEqual(response.status_code, 302)
        contest.refresh_from_db()
        self.assertTrue(contest.is_private)
        self.assertFalse(contest.is_locked)
        self.assertEqual(
            list(contest.private_contestants.values_list("pk", flat=True)),
            [self.curator.profile.pk],
        )

    def test_removing_last_private_contestant_cannot_publish_site_wide(self):
        contest = self._make_contest(
            "scopedprivate", author=self.author, is_visible=True
        )
        contest.private_contestants.add(self.outsider.profile)
        contest.refresh_from_db()
        self.assertTrue(contest.is_private)
        form = self._form(contest, self.author, private_contestants=[])
        self.assertFalse(form.is_valid())

    def test_visibility_always_editable_for_superuser(self):
        self.public_contest.is_visible = False
        self.public_contest.save()
        form = self._form(self.public_contest, self.superuser)
        self.assertFalse(form.fields["is_visible"].disabled)

    def test_clean_rejects_promotion_attempt_for_unscoped(self):
        """Server-side safety net catches the case where `disabled` was
        somehow bypassed (e.g. programmatic save, race)."""
        self.public_contest.is_visible = False
        self.public_contest.save()
        # Hand-craft form bypass: build form with user but force-enable the
        # field so cleaned_data carries the promotion attempt.
        with translation.override("en"):
            form = self._form(self.public_contest, self.author, is_visible="on")
            form.fields["is_visible"].disabled = False
            self.assertFalse(form.is_valid())
            self.assertIn("Only administrators", str(form.errors))

    def test_organizations_disabled_for_non_superuser(self):
        form = self._form(self.org_contest, self.author)
        self.assertTrue(form.fields["organizations"].disabled)

    def test_organizations_editable_for_superuser(self):
        form = self._form(self.org_contest, self.superuser)
        self.assertFalse(form.fields["organizations"].disabled)

    def test_banned_users_hidden_from_public_contest_edit_form(self):
        form = self._form(self.public_contest, self.superuser)
        self.assertNotIn("banned_users", form.fields)
        self.assertNotIn(
            "banned_users",
            [
                field_name
                for _section_label, field_names in CONTEST_EDIT_FIELD_SECTIONS
                for field_name in field_names
            ],
        )

    def test_forged_banned_users_post_is_ignored_by_public_form(self):
        self.public_contest.banned_users.add(self.outsider.profile)
        post = self._contest_edit_post_data(self.public_contest, [])
        post["banned_users"] = [str(self.curator.profile.id)]

        self.client.force_login(self.author)
        resp = self.client.post(
            reverse("contest_edit", args=[self.public_contest.key]), post
        )

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            list(self.public_contest.banned_users.values_list("id", flat=True)),
            [self.outsider.profile.id],
        )


class ContestEditRoleFieldTests(ContestEditTestBase):
    """Contest authors own role management; curators can edit content only."""

    def test_author_can_edit_role_fields(self):
        form = self._contest_edit_form(self.public_contest, self.author)
        self.assertFalse(form.fields["authors"].disabled)
        self.assertFalse(form.fields["curators"].disabled)
        self.assertFalse(form.fields["testers"].disabled)

    def test_curator_cannot_edit_role_fields(self):
        self.public_contest.curators.add(self.curator.profile)
        self._refresh_contest(self.public_contest)

        form = self._contest_edit_form(self.public_contest, self.curator)

        self.assertTrue(form.fields["authors"].disabled)
        self.assertTrue(form.fields["curators"].disabled)
        self.assertTrue(form.fields["testers"].disabled)

    def test_curator_forged_role_post_preserves_existing_roles(self):
        self.public_contest.curators.add(self.curator.profile)
        self._refresh_contest(self.public_contest)
        self.client.force_login(self.curator)

        post = self._contest_edit_post_data(self.public_contest, [])
        post["name"] = "Curator Content Edit"
        post["authors"] = [str(self.outsider.profile.id)]
        post["curators"] = []
        post["testers"] = [str(self.outsider.profile.id)]

        resp = self.client.post(
            reverse("contest_edit", args=[self.public_contest.key]), post
        )

        self.assertEqual(resp.status_code, 302)
        self.public_contest.refresh_from_db()
        self.assertEqual(self.public_contest.name, "Curator Content Edit")
        self.assertQuerySetEqual(
            self.public_contest.authors.order_by("id"),
            [self.author.profile],
            transform=lambda profile: profile,
        )
        self.assertQuerySetEqual(
            self.public_contest.curators.order_by("id"),
            [self.curator.profile],
            transform=lambda profile: profile,
        )
        self.assertFalse(self.public_contest.testers.exists())

    def test_force_enabled_curator_role_change_is_rejected(self):
        self.public_contest.curators.add(self.curator.profile)
        self._refresh_contest(self.public_contest)

        with translation.override("en"):
            form = self._contest_edit_form(
                self.public_contest,
                self.curator,
                authors=[str(self.outsider.profile.id)],
            )
            form.fields["authors"].disabled = False
            self.assertFalse(form.is_valid())
            self.assertIn("Only contest authors", str(form.errors))


class ContestEditAtomicityTests(ContestEditTestBase):
    """Bug #2: post() validates both forms before any DB write,
    and wraps the row saves in transaction.atomic()."""

    def test_invalid_form_rolls_back_row_deletions(self):
        # Add a problem-row so we have something to delete.
        problem = self._make_problem("atomicprob1")
        cp = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=problem,
            order=1,
            points=100,
        )
        self.client.force_login(self.author)
        url = reverse("contest_edit", args=[self.public_contest.key])

        post = {
            "key": self.public_contest.key,
            "name": self.public_contest.name,
            "authors": [str(p.id) for p in self.public_contest.authors.all()],
            "curators": [],
            "testers": [],
            "start_time": self.public_contest.start_time.isoformat(),
            "end_time": self.public_contest.end_time.isoformat(),
            "format_name": self.public_contest.format_name,
            "format_config": "this is NOT valid JSON {{",  # main form fails
            "is_visible": "on",
            "scoreboard_visibility": self.public_contest.scoreboard_visibility,
            "points_precision": "2",
            "description": "",
            "organizations": [],
            "private_contestants": [],
            "view_contest_scoreboard": [],
            "rows-TOTAL_FORMS": "1",
            "rows-INITIAL_FORMS": "1",
            "rows-MIN_NUM_FORMS": "0",
            "rows-MAX_NUM_FORMS": "1000",
            "rows-0-id": str(cp.id),
            "rows-0-order": "1",
            "rows-0-problem": "",  # row marked for delete
            "rows-0-quiz": "",
            "rows-0-points": "100",
            "rows-0-DELETE": "on",
        }

        resp = self.client.post(url, post)
        # Form re-rendered with errors (200), not redirected (302).
        self.assertEqual(resp.status_code, 200)
        # Row deletion was rolled back.
        self.assertTrue(ContestProblem.objects.filter(id=cp.id).exists())

    def test_organization_signal_flips_is_organization_private(self):
        """Sanity: adding an org via signal flips is_organization_private.
        Underpins ContestEditForm's correctness — the form doesn't manage
        this flag itself but relies on the m2m_changed signal."""
        contest = self.public_contest
        self.assertFalse(contest.is_organization_private)
        contest.organizations.add(self.org)
        contest.refresh_from_db()
        self.assertTrue(contest.is_organization_private)
        contest.organizations.clear()
        contest.refresh_from_db()
        self.assertFalse(contest.is_organization_private)


class ContestEditRescoreTests(ContestEditTestBase):
    def test_admin_inline_defers_participation_recompute(self):
        problem = self._make_problem("rescore-admin-hidden")
        contest_problem = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=problem,
            order=1,
            points=100,
        )
        ContestParticipation.objects.create(
            contest=self.public_contest, user=self.author.profile
        )
        form_class = modelform_factory(
            ContestProblem,
            form=ContestProblemInlineForm,
            fields=("is_result_hidden",),
        )
        form = form_class(
            data={"is_result_hidden": "on"},
            instance=contest_problem,
        )
        self.assertTrue(form.is_valid(), form.errors)

        with patch.object(ContestParticipation, "recompute_results") as recompute:
            form.save()

        recompute.assert_not_called()
        contest_problem.refresh_from_db()
        self.assertTrue(contest_problem.is_result_hidden)

    def test_hidden_result_change_syncs_flags_without_synchronous_recompute(self):
        problem = self._make_problem("rescore-hidden")
        contest_problem = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=problem,
            order=1,
            points=100,
        )
        participation = ContestParticipation.objects.create(
            contest=self.public_contest, user=self.author.profile
        )
        contest_submission = ContestSubmission.objects.create(
            submission=self._make_submission(problem),
            problem=contest_problem,
            participation=participation,
            points=100,
        )
        post = self._contest_edit_post_data(
            self.public_contest,
            [
                {
                    "id": contest_problem.id,
                    "problem_id": problem.id,
                    "partial": True,
                    "is_result_hidden": True,
                }
            ],
        )
        post["format_config"] = ""
        self.client.force_login(self.author)

        with patch.object(
            ContestParticipation, "recompute_results"
        ) as recompute, patch(
            "judge.utils.contest.rescore_contest.s"
        ) as task_signature, self.captureOnCommitCallbacks(
            execute=True
        ):
            response = self.client.post(
                reverse("contest_edit", args=[self.public_contest.key]), post
            )

        self.assertEqual(response.status_code, 302)
        recompute.assert_not_called()
        task_signature.assert_called_once_with(self.public_contest.key)
        task_signature.return_value.delay.assert_called_once_with()
        contest_submission.refresh_from_db()
        self.assertTrue(contest_submission.is_result_hidden)

    def test_unchanged_rows_do_not_force_rescore(self):
        self.public_contest.format_config = {}
        self.public_contest.save(update_fields=["format_config"])
        problem = self._make_problem("rescore-unchanged")
        contest_problem = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=problem,
            order=1,
            points=100,
        )
        post = self._contest_edit_post_data(
            self.public_contest,
            [
                {
                    "id": contest_problem.id,
                    "problem_id": problem.id,
                    "partial": True,
                }
            ],
        )
        self.client.force_login(self.author)

        with patch(
            "judge.views.contests.maybe_trigger_contest_rescore"
        ) as trigger_rescore:
            response = self.client.post(
                reverse("contest_edit", args=[self.public_contest.key]), post
            )

        self.assertEqual(response.status_code, 302)
        trigger_rescore.assert_called_once()
        _form, contest, rows_changed = trigger_rescore.call_args.args
        self.assertEqual(contest.id, self.public_contest.id)
        self.assertFalse(rows_changed)


class ContestEditSemanticRowsTests(ContestEditTestBase):
    def test_preview_counts_submissions_deleted_by_problem_replacement(self):
        original_problem = self._make_problem("semantic-preview-1")
        replacement_problem = self._make_problem("semantic-preview-2")
        contest_problem = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=original_problem,
            order=1,
            points=100,
        )
        participation = ContestParticipation.objects.create(
            contest=self.public_contest, user=self.author.profile
        )
        ContestSubmission.objects.create(
            submission=self._make_submission(original_problem),
            problem=contest_problem,
            participation=participation,
            points=100,
        )

        self.client.force_login(self.author)
        post = self._contest_edit_post_data(
            self.public_contest,
            [
                {
                    "id": contest_problem.id,
                    "problem_id": replacement_problem.id,
                    "partial": True,
                }
            ],
        )
        post["preview_contest_problem_submission_delete"] = "1"

        response = self.client.post(
            reverse("contest_edit", args=[self.public_contest.key]),
            post,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["delete_count"], 1)
        self.assertTrue(response.json()["requires_confirmation"])
        contest_problem.refresh_from_db()
        self.assertEqual(contest_problem.problem, original_problem)

    def test_preview_row_validation_error_is_marked_for_normal_submit(self):
        problem = self._make_problem("semantic-preview-invalid")
        contest_problem = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=problem,
            order=1,
            points=100,
        )

        self.client.force_login(self.author)
        post = self._contest_edit_post_data(
            self.public_contest,
            [
                {
                    "id": contest_problem.id,
                    "problem_id": problem.id,
                    "partial": True,
                },
                {
                    "problem_id": problem.id,
                    "partial": True,
                },
            ],
        )
        post["preview_contest_problem_submission_delete"] = "1"

        response = self.client.post(
            reverse("contest_edit", args=[self.public_contest.key]),
            post,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])
        self.assertTrue(response.json()["validation_error"])
        contest_problem.refresh_from_db()
        self.assertEqual(contest_problem.problem, problem)

    def test_stale_duplicate_add_post_reports_form_error(self):
        problem = self._make_problem("semantic-stale-add")
        post = self._contest_edit_post_data(
            self.public_contest,
            [
                {
                    "problem_id": problem.id,
                    "partial": True,
                }
            ],
        )
        self.client.force_login(self.author)
        url = reverse("contest_edit", args=[self.public_contest.key])

        with translation.override("en"):
            response = self.client.post(url, post)
            self.assertEqual(response.status_code, 302)

            preview_post = post.copy()
            preview_post["preview_contest_problem_submission_delete"] = "1"
            response = self.client.post(
                url,
                preview_post,
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(response.status_code, 400)
            self.assertTrue(response.json()["validation_error"])
            self.assertIn("Reload the page and try again", response.json()["error"])

            response = self.client.post(url, post)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Reload the page and try again")

        self.assertEqual(
            ContestProblem.objects.filter(
                contest=self.public_contest, problem=problem
            ).count(),
            1,
        )

    def test_replacing_problem_requires_confirmation_before_deleting_submissions(self):
        original_problem = self._make_problem("semantic-save-1")
        replacement_problem = self._make_problem("semantic-save-2")
        contest_problem = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=original_problem,
            order=1,
            points=100,
        )
        participation = ContestParticipation.objects.create(
            contest=self.public_contest, user=self.author.profile
        )
        contest_submission = ContestSubmission.objects.create(
            submission=self._make_submission(original_problem),
            problem=contest_problem,
            participation=participation,
            points=100,
        )
        post = self._contest_edit_post_data(
            self.public_contest,
            [
                {
                    "id": contest_problem.id,
                    "problem_id": replacement_problem.id,
                    "partial": True,
                }
            ],
        )

        self.client.force_login(self.author)
        response = self.client.post(
            reverse("contest_edit", args=[self.public_contest.key]), post
        )

        self.assertEqual(response.status_code, 200)
        contest_problem.refresh_from_db()
        self.assertEqual(contest_problem.problem, original_problem)
        self.assertTrue(
            ContestSubmission.objects.filter(id=contest_submission.id).exists()
        )

        post["confirm_contest_problem_submission_delete"] = "1"
        response = self.client.post(
            reverse("contest_edit", args=[self.public_contest.key]), post
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(ContestProblem.objects.filter(id=contest_problem.id).exists())
        replacement_row = ContestProblem.objects.get(
            contest=self.public_contest, problem=replacement_problem
        )
        self.assertEqual(replacement_row.order, 1)
        self.assertFalse(
            ContestSubmission.objects.filter(id=contest_submission.id).exists()
        )

    def test_reordering_problem_rows_preserves_contest_submission_links(self):
        first_problem = self._make_problem("semantic-order-1")
        second_problem = self._make_problem("semantic-order-2")
        first_row = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=first_problem,
            order=1,
            points=100,
        )
        second_row = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=second_problem,
            order=2,
            points=100,
        )
        participation = ContestParticipation.objects.create(
            contest=self.public_contest, user=self.author.profile
        )
        contest_submission = ContestSubmission.objects.create(
            submission=self._make_submission(second_problem),
            problem=second_row,
            participation=participation,
            points=100,
        )
        post = self._contest_edit_post_data(
            self.public_contest,
            [
                {
                    "id": second_row.id,
                    "problem_id": second_problem.id,
                    "order": 1,
                    "partial": True,
                },
                {
                    "id": first_row.id,
                    "problem_id": first_problem.id,
                    "order": 2,
                    "partial": True,
                },
            ],
        )

        self.client.force_login(self.author)
        response = self.client.post(
            reverse("contest_edit", args=[self.public_contest.key]), post
        )

        self.assertEqual(response.status_code, 302)
        contest_submission.refresh_from_db()
        second_row.refresh_from_db()
        first_row.refresh_from_db()
        self.assertEqual(contest_submission.problem, second_row)
        self.assertEqual(second_row.order, 1)
        self.assertEqual(first_row.order, 2)

    def test_unchanged_problem_rows_are_not_saved(self):
        first_problem = self._make_problem("semantic-unchanged-1")
        second_problem = self._make_problem("semantic-unchanged-2")
        unchanged_row = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=first_problem,
            order=1,
            points=100,
            partial=True,
        )
        changed_row = ContestProblem.objects.create(
            contest=self.public_contest,
            problem=second_problem,
            order=2,
            points=100,
            partial=True,
        )
        post = self._contest_edit_post_data(
            self.public_contest,
            [
                {
                    "id": unchanged_row.id,
                    "problem_id": first_problem.id,
                    "order": 1,
                    "partial": True,
                },
                {
                    "id": changed_row.id,
                    "problem_id": second_problem.id,
                    "order": 3,
                    "partial": True,
                },
            ],
        )

        original_save = ContestProblem.save
        saved_ids = []

        def counting_save(instance, *args, **kwargs):
            saved_ids.append(instance.id)
            return original_save(instance, *args, **kwargs)

        self.client.force_login(self.author)
        with patch.object(ContestProblem, "save", counting_save):
            response = self.client.post(
                reverse("contest_edit", args=[self.public_contest.key]), post
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(saved_ids, [changed_row.id])
        unchanged_row.refresh_from_db()
        changed_row.refresh_from_db()
        self.assertEqual(unchanged_row.order, 1)
        self.assertEqual(changed_row.order, 3)


class ContestEditRedirectTests(ContestEditTestBase):
    """The old org-edit and course-edit URLs must redirect to the new
    standalone page (perm enforcement happens at the destination)."""

    def test_org_contest_edit_redirects_to_standalone(self):
        self.client.force_login(self.org_admin)
        old_url = reverse(
            "organization_contest_edit",
            args=[self.org.id, self.org.slug, self.org_contest.key],
        )
        resp = self.client.get(old_url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url,
            reverse("contest_edit", args=[self.org_contest.key]),
        )

    def test_course_contest_edit_redirects_to_standalone(self):
        self.client.force_login(self.teacher)
        old_url = reverse(
            "edit_course_contest",
            args=[self.course.slug, self.course_contest.key],
        )
        resp = self.client.get(old_url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url,
            reverse("contest_edit", args=[self.course_contest.key]),
        )


class ContestSidebarAdminTabTests(ContestEditTestBase):
    """The Admin tab on the contest sidebar must be visible only to
    superusers, even when the user has the `change_contest` perm."""

    def test_admin_tab_hidden_for_non_superuser_with_change_contest_perm(self):
        # Grant change_contest perm via group, like the prod Contest Setter.
        perm = Permission.objects.get(
            content_type__app_label="judge", codename="change_contest"
        )
        group, _ = Group.objects.get_or_create(name="TestContestSetter")
        group.permissions.add(perm)
        self.author.groups.add(group)
        self.assertTrue(self.author.has_perm("judge.change_contest"))
        self.assertFalse(self.author.is_superuser)

        self.client.force_login(self.author)
        resp = self.client.get(reverse("contest_view", args=[self.public_contest.key]))
        self.assertEqual(resp.status_code, 200)
        # Edit tab visible, Admin tab NOT visible.
        edit_url = reverse("contest_edit", args=[self.public_contest.key])
        admin_url = reverse("admin:judge_contest_change", args=[self.public_contest.id])
        self.assertContains(resp, f'href="{edit_url}"')
        self.assertNotContains(resp, f'href="{admin_url}"')

    def test_admin_tab_visible_for_superuser(self):
        self.client.force_login(self.superuser)
        resp = self.client.get(reverse("contest_view", args=[self.public_contest.key]))
        self.assertEqual(resp.status_code, 200)
        admin_url = reverse("admin:judge_contest_change", args=[self.public_contest.id])
        self.assertContains(resp, f'href="{admin_url}"')

    def test_neither_tab_visible_for_outsider(self):
        self.client.force_login(self.outsider)
        resp = self.client.get(reverse("contest_view", args=[self.public_contest.key]))
        self.assertEqual(resp.status_code, 200)
        edit_url = reverse("contest_edit", args=[self.public_contest.key])
        admin_url = reverse("admin:judge_contest_change", args=[self.public_contest.id])
        self.assertNotContains(resp, f'href="{edit_url}"')
        self.assertNotContains(resp, f'href="{admin_url}"')
