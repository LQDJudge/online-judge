from django.template.defaultfilters import floatformat
from django.utils.formats import get_format


def format_points(value, precision=2):
    """Round for display using Django's locale and omit insignificant zeros."""
    text = floatformat(value, precision)
    if not precision or not text:
        return text
    return text.rstrip("0").removesuffix(get_format("DECIMAL_SEPARATOR"))
