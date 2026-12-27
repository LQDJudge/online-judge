from unittest.mock import patch

from django.http import HttpResponse
from django.test import SimpleTestCase, override_settings

from judge.markdown import markdown, prefetch_markdown, _iframe_host_allowed
from judge.middleware import ContentSecurityPolicyMiddleware

ALLOWED = [
    "www.youtube.com",
    "youtube.com",
    "docs.google.com",
]


@override_settings(IFRAME_ALLOWED_HOSTS=ALLOWED)
class IframeHostAllowedTest(SimpleTestCase):
    def test_allowlisted_hosts_pass(self):
        for src in (
            "https://www.youtube.com/embed/x",
            "https://youtube.com/embed/x",
            "https://docs.google.com/document/d/x",
            "https://WWW.YouTube.CoM/embed/x",
            "https://www.youtube.com:443/embed/x",
        ):
            with self.subTest(src=src):
                self.assertTrue(_iframe_host_allowed(src))

    def test_missing_or_unlisted_hosts_are_blocked(self):
        for src in (
            None,
            "",
            "https://evil.example/login",
            "https://youtube.com.evil.example/x",
            "https://youtube.com@evil.example/x",
        ):
            with self.subTest(src=src):
                self.assertFalse(_iframe_host_allowed(src))


@override_settings(IFRAME_ALLOWED_HOSTS=ALLOWED)
class MarkdownIframeSanitizeTest(SimpleTestCase):
    @patch("judge.markdown._cached_markdown.batch")
    def test_prefetch_markdown_batches_unique_values(self, batch):
        prefetch_markdown(["first", "second", "first"], lazy_load=False)

        batch.assert_called_once_with([("first", False), ("second", False)])

    def test_allowed_iframe_kept(self):
        html = markdown('<iframe src="https://www.youtube.com/embed/abc"></iframe>')
        self.assertIn("<iframe", html)
        self.assertIn("www.youtube.com/embed/abc", html)

    def test_disallowed_iframe_becomes_link(self):
        html = markdown('<iframe src="https://evil.example/fake-login"></iframe>')
        self.assertNotIn("<iframe", html)
        # The URL is preserved as a plain, non-embedding link.
        self.assertIn("https://evil.example/fake-login", html)
        self.assertIn("<a", html)

    def test_subdomain_trick_iframe_blocked(self):
        html = markdown('<iframe src="https://youtube.com.evil.example/x"></iframe>')
        self.assertNotIn("<iframe", html)

    def test_youtube_link_autoembed_kept(self):
        # The YouTube markdown extension turns a bare link into an embed iframe;
        # that iframe targets www.youtube.com and must survive sanitizing.
        html = markdown("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertIn("<iframe", html)
        self.assertIn("youtube.com/embed/", html)


@override_settings(
    IFRAME_ALLOWED_HOSTS=["www.youtube.com", "docs.google.com"],
    CSP_FRAME_ALLOWED_HOSTS=["challenges.cloudflare.com"],
    MEDIA_URL="/media/",
)
class ContentSecurityPolicyMiddlewareTest(SimpleTestCase):
    def _make_response(self):
        middleware = ContentSecurityPolicyMiddleware(lambda request: HttpResponse("ok"))
        return middleware(request=None)

    def test_frame_src_directive_set(self):
        response = self._make_response()
        csp = response["Content-Security-Policy"]
        self.assertIn("frame-src", csp)
        self.assertIn("'self'", csp)
        self.assertIn("https://www.youtube.com", csp)
        self.assertIn("https://docs.google.com", csp)
        self.assertIn("https://challenges.cloudflare.com", csp)
        self.assertNotIn("default-src", csp)
        self.assertNotIn("/media/", csp)

    def test_csp_only_hosts_do_not_allow_markdown_iframes(self):
        html = markdown(
            '<iframe src="https://challenges.cloudflare.com/turnstile/v0/foo"></iframe>'
        )
        self.assertNotIn("<iframe", html)

    @override_settings(MEDIA_URL="https://cdn.example.com/media/")
    def test_remote_media_origin_allowed_for_pdf_embeds(self):
        csp = self._make_response()["Content-Security-Policy"]
        self.assertIn("https://cdn.example.com", csp)
        self.assertNotIn("https://cdn.example.com/media/", csp)

    def test_existing_policy_not_overridden(self):
        existing = "frame-src 'none'"

        def get_response(request):
            resp = HttpResponse("ok")
            resp["Content-Security-Policy"] = existing
            return resp

        middleware = ContentSecurityPolicyMiddleware(get_response)
        self.assertEqual(middleware(None)["Content-Security-Policy"], existing)
