"""Shared rolling limits for LQDOJ views."""

import logging
import math
import re
import time
from bisect import bisect_right
from functools import wraps
from typing import Callable, List, Optional, Union

from django.core.cache import caches
from django.http import HttpRequest, HttpResponse
from django.urls import resolve
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)


class RateLimitExceeded(Exception):
    """Exception raised when rate limit is exceeded"""

    pass


class RateLimitUnavailable(Exception):
    """Cannot safely admit a request that requires a working quota store."""


def parse_rate(rate: str) -> tuple[int, int]:
    """Parse rates such as 10/m or 1/3s."""
    match = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)?([smhd])", rate.lower())
    if not match:
        raise ValueError(f"Invalid rate format: {rate}")
    count, duration, unit = match.groups()
    return (
        int(count),
        int(duration or 1) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit],
    )


def get_cache_key(request: HttpRequest, key_type: str, view_name: str) -> str:
    """
    Generate cache key for rate limiting

    Args:
        request: Django HTTP request
        key_type: Type of key (user, ip, header:name, or custom)
        view_name: Name of the view being rate limited

    Returns:
        Cache key string
    """
    if key_type == "user":
        if request.user.is_authenticated:
            identifier = str(request.user.id)
        else:
            # Fall back to IP for anonymous users
            identifier = get_client_ip(request)
    elif key_type == "ip":
        identifier = get_client_ip(request)
    elif key_type.startswith("header:"):
        header_name = key_type[7:]  # Remove "header:" prefix
        identifier = request.META.get(
            f"HTTP_{header_name.upper().replace('-', '_')}", "unknown"
        )
    else:
        # For callable keys or other custom keys
        identifier = str(key_type)

    return f"ratelimit:{key_type}:{identifier}:{view_name}"


def get_client_ip(request: HttpRequest) -> str:
    """
    Get client IP address from request

    Args:
        request: Django HTTP request

    Returns:
        Client IP address
    """
    # Check for forwarded IP first (for reverse proxies)
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()

    # Check for real IP (some proxy configurations)
    x_real_ip = request.META.get("HTTP_X_REAL_IP")
    if x_real_ip:
        return x_real_ip

    # Fall back to remote address
    return request.META.get("REMOTE_ADDR", "unknown")


def _rate_cache():
    # A request-local cache can return stale values after another worker writes.
    return caches["primary"] if "primary" in caches else caches["default"]


def _rate_info(rates, *, busy=False):
    now = time.time()
    return {
        f"rate_{i}": {
            "limit": n,
            "period": seconds,
            "current": n if busy else 0,
            "limited": busy,
            "reset": now + (1 if busy else seconds),
            "rate_string": f"{n}/{seconds}s",
        }
        for i, (n, seconds) in enumerate(rates)
    }


def _check_windows(key, rates):
    """Check and charge every window together. Retain at most the largest quota."""
    store = _rate_cache()
    lock = key + ":lock"
    # Serialize only the cache read/modify/write, never the view or bridge call.
    for pause in (0, 0.001, 0.002, 0.004, 0.008, 0.016, 0.032):
        if pause:
            time.sleep(pause)
        acquired = time.monotonic()
        if store.add(lock, 1, timeout=5):
            break
    else:
        # Contention is not an outage. Do not bypass quotas under heavy load.
        return True, _rate_info(rates, busy=True)

    try:
        history = store.get(key, [])
        now = time.time()
        longest = max(period for _, period in rates)
        history = history[bisect_right(history, now - longest) :]
        # Keep the list sorted even on hosts with slightly different clocks.
        if history:
            now = max(now, history[-1])
        info = _rate_info(rates)
        for item in info.values():
            limit, period = item["limit"], item["period"]
            item["current"] = len(history) - bisect_right(history, now - period)
            if item["current"] >= limit:
                item["limited"] = True
                item["reset"] = history[-limit] + period
        blocked = any(item["limited"] for item in info.values())
        if not blocked:
            if time.monotonic() - acquired >= 4:
                raise RateLimitUnavailable("Rate limit cache timed out")
            capacity = max(limit for limit, _ in rates)
            if (
                store.set(key, (history + [now])[-capacity:], timeout=longest + 1)
                is False
            ):
                raise RateLimitUnavailable("Rate limit write failed")
            for item in info.values():
                item["current"] += 1
        return blocked, info
    finally:
        # If the lease may have expired, leave a newer owner's lock alone.
        if time.monotonic() - acquired < 4:
            store.delete(lock)


def check_multiple_rates_sliding_counter(
    cache_key_base: str, rates: List[tuple[int, int]], *, fail_open=True
) -> tuple[bool, dict]:
    """Rejected requests consume none of the configured quotas."""
    signature = "-".join(f"{n}.{seconds}" for n, seconds in rates)
    try:
        return _check_windows(f"{cache_key_base}:v2:{signature}", rates)
    except Exception as exc:
        if not fail_open:
            raise RateLimitUnavailable from exc
        logger.warning("Rate limit cache unavailable", exc_info=True)
        return False, _rate_info(rates)


def is_rate_limited_sliding_counter(
    cache_key: str, rate_count: int, rate_period: int
) -> tuple[bool, int, int]:
    limited, info = check_multiple_rates_sliding_counter(
        cache_key, [(rate_count, rate_period)]
    )
    item = info["rate_0"]
    return limited, item["current"], math.ceil(item["reset"])


def create_rate_limit_response(
    request: HttpRequest, rate_info: dict, reset_time: int = None
) -> HttpResponse:
    if "rate_0" in rate_info:
        # The caller must wait until all violated windows allow another request.
        rate_info = max(
            (r for r in rate_info.values() if r["limited"]), key=lambda r: r["reset"]
        )
    limit = rate_info["limit"]
    count = rate_info.get("current", rate_info.get("count", 0))
    reset = reset_time or rate_info["reset"]
    response = HttpResponse(
        _("Rate limit exceeded"), status=429, content_type="text/plain"
    )
    response["X-RateLimit-Limit"] = str(limit)
    response["X-RateLimit-Remaining"] = str(max(0, limit - count))
    response["X-RateLimit-Reset"] = str(math.ceil(reset))
    response["Retry-After"] = str(max(1, math.ceil(reset - time.time())))
    return response


def ratelimit(
    key: Union[str, Callable] = "ip",
    rate: Optional[Union[str, List[str]]] = None,
    method: Optional[List[str]] = None,
    block: bool = True,
    fail_open: bool = True,
) -> Callable:
    """Limit all matching requests. Expensive views can opt out of fail-open."""
    if isinstance(rate, str):
        rate = [rate]
    if not isinstance(rate, list) or not rate:
        raise ValueError("Specify at least one rate")
    rates = [parse_rate(value) for value in rate]

    # Normalize method list
    if method is not None:
        method = [m.upper() for m in method]

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(request: HttpRequest, *args, **kwargs):
            # Check if we should rate limit this method
            if method is not None and request.method.upper() not in method:
                return func(request, *args, **kwargs)

            # Get view name for cache key
            try:
                view_name = resolve(request.path).url_name or func.__name__
            except Exception:
                view_name = func.__name__

            # Determine the key for rate limiting
            if callable(key):
                try:
                    key_value = key(request)
                    cache_key_base = f"ratelimit:custom:{key_value}:{view_name}"
                except Exception as e:
                    logger.warning(f"Custom rate limit key function failed: {e}")
                    # Fall back to IP-based rate limiting
                    cache_key_base = get_cache_key(request, "ip", view_name)
            else:
                cache_key_base = get_cache_key(request, key, view_name)

            is_limited, rate_info = check_multiple_rates_sliding_counter(
                cache_key_base, rates, fail_open=fail_open
            )
            if is_limited and block:
                return create_rate_limit_response(request, rate_info)

            if len(rates) == 1:
                item = rate_info["rate_0"]
                rate_info = {**item, "count": item["current"]}
            request.rate_limit_status = rate_info

            return func(request, *args, **kwargs)

        return wrapper

    return decorator


# Alias for compatibility
ratelimit_decorator = ratelimit
