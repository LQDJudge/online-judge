from inspect import signature

from django.core.cache import cache
from django.core.handlers.wsgi import WSGIRequest
from django.db import connection, models
from django.db.models import ForeignKey
from django.db.models.query import QuerySet

import xxhash

MAX_NUM_CHAR = 20
NONE_RESULT = "__None__"  # Placeholder for None values in caching

# Registry of cache_wrapper prefixes -> "module.qualname" of the first function
# that registered under each prefix. Used to fail loudly on prefix collisions
# so two functions never silently share a cache key space.
_CACHE_PREFIXES = {}


# Utility functions
def arg_to_str(arg):
    """Convert arguments to strings for generating cache keys."""
    if hasattr(arg, "id"):
        return str(arg.id)
    if isinstance(arg, list) or isinstance(arg, QuerySet):
        return xxhash.xxh64_hexdigest(str(list(arg)))[:MAX_NUM_CHAR]

    arg_str = str(arg)
    if len(arg_str) > MAX_NUM_CHAR:
        hash_suffix = xxhash.xxh64_hexdigest(arg_str)[: MAX_NUM_CHAR - 4]
        return f"{arg_str[:4]}{hash_suffix}"
    return arg_str


def filter_args(args_list):
    """Filter out arguments that are not relevant for caching (e.g., WSGIRequest)."""
    return [x for x in args_list if not isinstance(x, WSGIRequest)]


def cache_wrapper(
    prefix,
    timeout=None,
    expected_type=None,
    batch_fn=None,
    transaction_sensitive=False,
    key_version=None,
):
    """Cache results; opt out inside transactions for mutable authorization data.

    Transaction-sensitive results neither read nor populate shared cache until
    commit. Callers still invalidate before writes and again after commit.
    A key_version callback can invalidate a family of cached results together.
    """

    def decorator(func):
        # Compute the parameter name list once at decoration time. inspect.signature
        # is ~5us per call; `func` is immutable so we only need it once.
        param_names = list(signature(func).parameters.keys())

        def get_key(*args, **kwargs):
            args_list = list(args)
            args_list += [kwargs.get(k) for k in param_names[len(args) :]]
            args_list = filter_args(args_list)
            args_list = [arg_to_str(i) for i in args_list]
            key = prefix + ":" + ":".join(args_list)
            key = "".join("_" if ord(char) <= 32 else char for char in key)
            return key

        def versioned_key(key, version):
            return f"{key}:{version}" if version is not None else key

        owner = f"{func.__module__}.{func.__qualname__}"
        existing = _CACHE_PREFIXES.get(prefix)
        if existing and existing != owner:
            raise RuntimeError(
                f"cache_wrapper prefix collision: {prefix!r} is used by "
                f"both {existing} and {owner}. Pick a unique prefix."
            )
        _CACHE_PREFIXES[prefix] = owner

        def _validate_type(cache_key, result):
            if expected_type and not isinstance(result, expected_type):
                return False
            return True

        def wrapper(*args, **kwargs):
            if transaction_sensitive and connection.in_atomic_block:
                return func(*args, **kwargs)
            version = key_version() if key_version else None
            cache_key = versioned_key(get_key(*args, **kwargs), version)
            result = cache.get(cache_key)

            if result is not None and _validate_type(cache_key, result):
                if type(result) == str and result == NONE_RESULT:
                    result = None
                return result

            # Call the original function
            result = func(*args, **kwargs)
            cache.set(cache_key, NONE_RESULT if result is None else result, timeout)
            return result

        def dirty(*args, **kwargs):
            version = key_version() if key_version else None
            cache_key = versioned_key(get_key(*args, **kwargs), version)
            cache.delete(cache_key)

        def batch(args_list):
            """
            Process multiple function calls efficiently using batch caching.

            For each set of arguments in args_list:
            1. Generate cache keys and check if results are in cache
            2. For cache misses:
               - If batch_fn is provided, call it with all missing arguments at once
               - Otherwise, call the original function for each missing argument set
            3. Update cache with newly computed values
            4. Return results for all argument sets

            Args:
                args_list: List of argument lists to process

            Returns:
                List of results corresponding to each argument list
            """
            if transaction_sensitive and connection.in_atomic_block:
                return (
                    batch_fn(args_list)
                    if batch_fn
                    else [func(*args) for args in args_list]
                )
            version = key_version() if key_version else None
            keys = [versioned_key(get_key(*args), version) for args in args_list]
            key_to_args = dict(zip(keys, args_list))

            results = cache.get_many(keys)

            missing_keys = [k for k in keys if k not in results]
            missing_args = [key_to_args[k] for k in missing_keys]

            if missing_keys:
                if batch_fn:
                    missing_results = batch_fn(missing_args)
                    missing_values = dict(zip(missing_keys, missing_results))
                    for key, value in missing_values.items():
                        if value is None:
                            missing_values[key] = NONE_RESULT
                else:
                    missing_values = {}
                    for key, args in zip(missing_keys, missing_args):
                        result = func(*args)
                        missing_values[key] = NONE_RESULT if result is None else result

                cache.set_many(missing_values, timeout)
                results.update(missing_values)

            # Handle any keys still missing (e.g., batch_fn skipped deleted items)
            # Return None for missing keys rather than crashing
            final_results = [results.get(k, NONE_RESULT) for k in keys]

            return [None if r == NONE_RESULT else r for r in final_results]

        def dirty_multi(args_list):
            version = key_version() if key_version else None
            keys = [versioned_key(get_key(*args), version) for args in args_list]
            cache.delete_many(keys)

        wrapper.dirty = dirty
        wrapper.batch = batch
        wrapper.dirty_multi = dirty_multi

        return wrapper

    return decorator


class CacheableModel(models.Model):
    cache_version = 1  # Default version, override in subclasses
    cache_timeout = None  # Cache timeout in seconds (default: None)

    class Meta:
        abstract = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        cls = self.__class__
        if not hasattr(cls, "_fields_with_getters"):
            # Cache which fields have getter methods
            # Build in local variable first for thread safety
            fields_with_getters = {}
            for field in cls._meta.fields:
                field_name = field.name
                getter_name = f"get_{field_name}"
                fields_with_getters[field_name] = hasattr(cls, getter_name)

                # For ForeignKey fields, also check for get_{field}_id getter
                if isinstance(field, ForeignKey):
                    id_field_name = f"{field_name}_id"
                    id_getter_name = f"get_{id_field_name}"
                    fields_with_getters[id_field_name] = hasattr(cls, id_getter_name)
            cls._fields_with_getters = fields_with_getters

    @classmethod
    def get_cached_dict(self, id):
        """
        Override this method to define what data should be cached.
        Return a dictionary.
        """
        raise NotImplementedError("Subclasses must implement get_cached_dict()")

    @classmethod
    def dirty_cache(cls, *ids):
        raise NotImplementedError("Subclasses must implement dirty_cache()")

    @classmethod
    def instances_from_cached_results(cls, ids, cached_results, filter_missing=True):
        """Build lightweight model instances from results already fetched in a batch."""
        instances = []
        for object_id, cached_dict in zip(ids, cached_results):
            if cached_dict is None and filter_missing:
                continue

            instance = cls(id=object_id)
            if cached_dict is not None:
                # Keep the exact object returned by the cache. It is treated as read-only
                # by CacheableModel and avoids both a copy and another cache lookup.
                instance._cached_dict = cached_dict
            instances.append(instance)
        return instances

    def get_cached_value(self, key, default_value=None):
        """Get a value from the cached dictionary."""
        if not hasattr(self, "_cached_dict") or self._cached_dict is None:
            self._cached_dict = self.__class__.get_cached_dict(self.pk)
        return self._cached_dict.get(key, default_value)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.dirty_cache(self.id)

    def delete(self, *args, **kwargs):
        self.dirty_cache(self.id)
        super().delete(*args, **kwargs)

    def __getattribute__(self, name):
        # Avoid recursion for certain attributes
        if name in ("_meta", "_state", "__class__", "__dict__", "id"):
            return super().__getattribute__(name)

        if not self.id:
            return super().__getattribute__(name)

        try:
            # Get class to check for field names cache
            cls = super().__getattribute__("__class__")

            if cls._fields_with_getters.get(name, False):
                is_adding = (
                    super().__getattribute__("_state").adding
                    if hasattr(super().__getattribute__("_state"), "adding")
                    else True
                )
                is_loaded = not is_adding

                # Use getter if:
                # 1. This isn't a database instance (a fresh Model() call)
                # 2. The field isn't loaded or is deferred
                if not is_loaded:
                    getter_method_name = f"get_{name}"
                    if hasattr(
                        super().__getattribute__("__class__"), getter_method_name
                    ):
                        getter_method = super().__getattribute__(getter_method_name)
                        if callable(getter_method):
                            return getter_method()
                elif hasattr(super(), "get_deferred_fields"):
                    deferred_method = super().__getattribute__("get_deferred_fields")
                    is_deferred = name in deferred_method()
                    if is_deferred:
                        getter_method_name = f"get_{name}"
                        if hasattr(
                            super().__getattribute__("__class__"), getter_method_name
                        ):
                            getter_method = super().__getattribute__(getter_method_name)
                            if callable(getter_method):
                                return getter_method()
        except Exception:
            pass

        return super().__getattribute__(name)
