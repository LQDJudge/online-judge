"""
Tests for the built-in rate limiting system
"""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch, MagicMock

from django.test import SimpleTestCase, TestCase, RequestFactory
from django.contrib.auth.models import User
from django.core.cache import cache
from django.http import HttpResponse

from judge.utils.ratelimit import (
    parse_rate,
    get_cache_key,
    get_client_ip,
    is_rate_limited_sliding_counter,
    check_multiple_rates_sliding_counter,
    create_rate_limit_response,
    ratelimit,
)


class ParseRateTestCase(SimpleTestCase):
    """Test rate parsing functionality"""

    def test_parse_valid_rates(self):
        """Test parsing of valid rate strings"""
        test_cases = [
            ("30/h", (30, 3600)),
            ("1/3s", (1, 3)),
            ("200/h", (200, 3600)),
            ("10/m", (10, 60)),
            ("5/s", (5, 1)),
            ("1/d", (1, 86400)),
            ("100/H", (100, 3600)),  # Case insensitive
        ]

        for rate_str, expected in test_cases:
            with self.subTest(rate=rate_str):
                result = parse_rate(rate_str)
                self.assertEqual(result, expected)

    def test_parse_invalid_rates(self):
        """Test parsing of invalid rate strings"""
        invalid_rates = [
            "",
            "30",
            "30/",
            "/h",
            "30/x",
            "abc/h",
            "30/hour",
            "30-h",
            "0/m",
            "2/0s",
        ]

        for rate_str in invalid_rates:
            with self.subTest(rate=rate_str):
                with self.assertRaises(ValueError):
                    parse_rate(rate_str)


class GetClientIpTestCase(SimpleTestCase):
    def test_client_ip_precedence(self):
        request = RequestFactory().get(
            "/",
            HTTP_X_FORWARDED_FOR="192.168.1.1, 10.0.0.1",
            HTTP_X_REAL_IP="192.168.1.2",
            REMOTE_ADDR="192.168.1.3",
        )
        self.assertEqual(get_client_ip(request), "192.168.1.1")
        del request.META["HTTP_X_FORWARDED_FOR"]
        self.assertEqual(get_client_ip(request), "192.168.1.2")
        del request.META["HTTP_X_REAL_IP"]
        self.assertEqual(get_client_ip(request), "192.168.1.3")
        del request.META["REMOTE_ADDR"]
        self.assertEqual(get_client_ip(request), "unknown")


class GetCacheKeyTestCase(TestCase):
    """Test cache key generation"""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            username="testuser", email="test@example.com", password="testpass"
        )

    def test_user_key_authenticated(self):
        """Test cache key for authenticated user"""
        request = self.factory.get("/")
        request.user = self.user

        key = get_cache_key(request, "user", "test_view")
        expected = f"ratelimit:user:{self.user.id}:test_view"
        self.assertEqual(key, expected)

    def test_user_key_anonymous(self):
        """Test cache key for anonymous user falls back to IP"""
        request = self.factory.get("/")
        request.user = MagicMock()
        request.user.is_authenticated = False
        request.META["REMOTE_ADDR"] = "192.168.1.1"

        key = get_cache_key(request, "user", "test_view")
        expected = "ratelimit:user:192.168.1.1:test_view"
        self.assertEqual(key, expected)

    def test_ip_key(self):
        """Test cache key for IP-based rate limiting"""
        request = self.factory.get("/")
        request.META["REMOTE_ADDR"] = "192.168.1.1"

        key = get_cache_key(request, "ip", "test_view")
        expected = "ratelimit:ip:192.168.1.1:test_view"
        self.assertEqual(key, expected)

    def test_header_key(self):
        """Test cache key for header-based rate limiting"""
        request = self.factory.get("/")
        request.META["HTTP_X_API_KEY"] = "test-api-key"

        key = get_cache_key(request, "header:x-api-key", "test_view")
        expected = "ratelimit:header:x-api-key:test-api-key:test_view"
        self.assertEqual(key, expected)


class IsRateLimitedTestCase(TestCase):
    """Test rate limiting logic"""

    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    @patch("time.time", return_value=1000)
    def test_counter_blocks_only_after_limit(self, now):
        for period in (10, 3600):
            with self.subTest(period=period):
                for expected in range(1, 6):
                    limited, count, reset = is_rate_limited_sliding_counter(
                        "test_key", 5, period
                    )
                    self.assertFalse(limited)
                    self.assertEqual(count, expected)
                    self.assertGreater(reset, now.return_value)
                limited, count, _ = is_rate_limited_sliding_counter(
                    "test_key", 5, period
                )
                self.assertTrue(limited)
                self.assertEqual(count, 5)

    @patch("time.time")
    def test_sliding_window_cleanup(self, mock_time):
        """Test that sliding window counter handles window transitions"""
        cache_key = "test_key_cleanup"

        # Set initial time
        mock_time.return_value = 1000

        # Make 3 requests
        for i in range(3):
            is_rate_limited_sliding_counter(cache_key, 5, 60)  # 5 requests per minute

        # Move time forward by 61 seconds (past the window)
        mock_time.return_value = 1061

        # Next request should not be limited (window has rotated)
        is_limited, count, reset_time = is_rate_limited_sliding_counter(
            cache_key, 5, 60
        )
        self.assertFalse(is_limited)
        self.assertEqual(count, 1)

    @patch("judge.utils.ratelimit._rate_cache")
    def test_cache_failure_allows_request(self, mock_cache):
        """Test that cache failures allow requests (fail-open)"""
        mock_cache.side_effect = Exception("Cache error")

        with self.assertLogs("judge.utils.ratelimit", level="WARNING"):
            is_limited, count, reset_time = is_rate_limited_sliding_counter(
                "test_key", 5, 3600
            )

        self.assertFalse(is_limited)
        self.assertEqual(count, 0)


class CreateRateLimitResponseTestCase(TestCase):
    """Test rate limit response creation"""

    def setUp(self):
        self.factory = RequestFactory()

    def test_response_status_and_headers(self):
        """Test that response has correct status and headers"""
        request = self.factory.get("/")
        reset_time = int(time.time()) + 3600

        rate_info = {
            "limited": True,
            "count": 35,
            "limit": 30,
            "reset": reset_time,
        }

        response = create_rate_limit_response(request, rate_info, reset_time)

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["X-RateLimit-Limit"], "30")
        self.assertEqual(response["X-RateLimit-Remaining"], "0")
        self.assertEqual(response["X-RateLimit-Reset"], str(reset_time))
        self.assertIn("Retry-After", response)


class RateLimitDecoratorTestCase(TestCase):
    """Test the ratelimit decorator"""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            username="testuser", email="test@example.com", password="testpass"
        )
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_decorator_allows_within_limit(self):
        """Test decorator allows requests within limit"""

        @ratelimit(key="ip", rate="5/h")
        def test_view(request):
            return HttpResponse("OK")

        request = self.factory.get("/")
        request.META["REMOTE_ADDR"] = "192.168.1.1"

        # Make 3 requests (within limit of 5)
        for i in range(3):
            response = test_view(request)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content.decode(), "OK")

    def test_decorator_blocks_over_limit(self):
        """Test decorator blocks requests over limit"""

        @ratelimit(key="ip", rate="2/h")
        def test_view(request):
            return HttpResponse("OK")

        request = self.factory.get("/")
        request.META["REMOTE_ADDR"] = "192.168.1.2"

        # Make 2 requests (at limit)
        for i in range(2):
            response = test_view(request)
            self.assertEqual(response.status_code, 200)

        # Third request should be blocked
        response = test_view(request)
        self.assertEqual(response.status_code, 429)

    def test_method_filtering(self):
        """Test that method filtering works"""

        @ratelimit(key="ip", rate="1/h", method=["POST"])
        def test_view(request):
            return HttpResponse("OK")

        request_get = self.factory.get("/")
        request_post = self.factory.post("/")
        request_get.META["REMOTE_ADDR"] = "192.168.1.3"
        request_post.META["REMOTE_ADDR"] = "192.168.1.3"

        # GET requests should not be rate limited
        response = test_view(request_get)
        self.assertEqual(response.status_code, 200)

        response = test_view(request_get)
        self.assertEqual(response.status_code, 200)

        # POST request should be rate limited
        response = test_view(request_post)
        self.assertEqual(response.status_code, 200)

        # Second POST should be blocked
        response = test_view(request_post)
        self.assertEqual(response.status_code, 429)

    def test_user_key_with_authenticated_user(self):
        """Test user-based rate limiting with authenticated user"""

        @ratelimit(key="user", rate="2/h")
        def test_view(request):
            return HttpResponse("OK")

        request = self.factory.get("/")
        request.user = self.user

        # Make 2 requests (at limit)
        for i in range(2):
            response = test_view(request)
            self.assertEqual(response.status_code, 200)

        # Third request should be blocked
        response = test_view(request)
        self.assertEqual(response.status_code, 429)

    def test_custom_key_function(self):
        """Test custom key function"""

        def custom_key(request):
            return f"custom_{request.META.get('HTTP_X_CUSTOM_ID', 'default')}"

        @ratelimit(key=custom_key, rate="1/h")
        def test_view(request):
            return HttpResponse("OK")

        request = self.factory.get("/")
        request.META["HTTP_X_CUSTOM_ID"] = "test123"

        # First request should work
        response = test_view(request)
        self.assertEqual(response.status_code, 200)

        # Second request should be blocked
        response = test_view(request)
        self.assertEqual(response.status_code, 429)

    def test_block_false_allows_over_limit(self):
        """Test that block=False allows requests over limit"""

        @ratelimit(key="ip", rate="1/h", block=False)
        def test_view(request):
            # Check if rate limit status is available
            if hasattr(request, "rate_limit_status"):
                if request.rate_limit_status["limited"]:
                    return HttpResponse("Limited but allowed", status=200)
            return HttpResponse("OK")

        request = self.factory.get("/")
        request.META["REMOTE_ADDR"] = "192.168.1.4"

        # First request
        response = test_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), "OK")

        # Second request should be allowed but marked as limited
        response = test_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), "Limited but allowed")

    def test_invalid_rate_raises_error(self):
        """Test that invalid rate format raises ValueError"""
        with self.assertRaises(ValueError):

            @ratelimit(key="ip", rate="invalid")
            def test_view(request):
                return HttpResponse("OK")

    def test_missing_rate_raises_error(self):
        """Test that missing rate raises ValueError"""
        with self.assertRaises(ValueError):

            @ratelimit(key="ip")
            def test_view(request):
                return HttpResponse("OK")

    def test_shorter_window_blocks_first(self):

        @ratelimit(key="ip", rate=["3/h", "2/m"])
        def test_view(request):
            return HttpResponse("OK")

        request = self.factory.get("/")
        request.META["REMOTE_ADDR"] = "192.168.1.5"

        # Make 2 requests (within both limits)
        for i in range(2):
            response = test_view(request)
            self.assertEqual(response.status_code, 200)

        # Third request should violate the 2/m limit
        response = test_view(request)
        self.assertEqual(response.status_code, 429)

    @patch("time.time")
    def test_rolling_minute_expires_one_request_at_a_time(self, clock):
        for instant, blocked in [
            (0, False),
            (3, False),
            (6, True),
            (59.99, True),
            (60, False),
            (62, True),
            (63, False),
        ]:
            clock.return_value = instant
            with self.subTest(instant=instant):
                self.assertEqual(
                    is_rate_limited_sliding_counter("minute", 2, 60)[0], blocked
                )

    @patch("time.time")
    def test_rejections_consume_no_other_quota_and_wait_for_all_windows(self, clock):
        @ratelimit(rate=["1/3s", "2/m", "3/h"])
        def view(request):
            return HttpResponse("ok")

        request = self.factory.get("/")
        for instant, delay in [
            (0, 0),
            (1, 2),
            (3, 0),
            (4, 56),
            (60, 0),
            (61, 3539),
            (3600, 0),
        ]:
            clock.return_value = instant + 0.25
            with self.subTest(instant=instant):
                response = view(request)
                self.assertEqual(response.status_code, 429 if delay else 200)
                self.assertEqual(int(response.get("Retry-After", 0)), delay)

    def test_simultaneous_requests_share_one_allowance(self):
        barrier = Barrier(8)

        def attempt(_):
            barrier.wait(timeout=5)
            return is_rate_limited_sliding_counter("parallel", 2, 60)[0]

        with ThreadPoolExecutor(max_workers=8) as workers:
            self.assertEqual(list(workers.map(attempt, range(8))).count(False), 2)

    @patch("judge.utils.ratelimit._rate_cache")
    def test_busy_lock_cannot_bypass_quota(self, store):
        store.return_value.add.return_value = False
        with patch("time.sleep"):
            limited, _, _ = is_rate_limited_sliding_counter("busy", 1, 60)
        self.assertTrue(limited)
        store.return_value.set.assert_not_called()
        store.return_value.delete.assert_not_called()

    def test_multiple_rate_details(self):
        cache_key_base = "test_multi"
        rates = [(10, 3600), (5, 60)]  # 10/h and 5/m

        # Test multiple rate checking
        is_limited, rate_info = check_multiple_rates_sliding_counter(
            cache_key_base, rates
        )

        self.assertFalse(is_limited)
        self.assertEqual(len(rate_info), 2)
        self.assertIn("rate_0", rate_info)
        self.assertIn("rate_1", rate_info)

        # Verify rate info structure
        for rate_key, info in rate_info.items():
            self.assertIn("limit", info)
            self.assertIn("period", info)
            self.assertIn("current", info)
            self.assertIn("limited", info)
            self.assertIn("reset", info)
            self.assertIn("rate_string", info)
