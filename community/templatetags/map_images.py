import re

from django import template
from django.contrib.staticfiles import finders

register = template.Library()


@register.filter
def map_screenshot(map_name):
    if not isinstance(map_name, str) or not re.fullmatch(r"[a-zA-Z0-9_+.-]+", map_name):
        return ""
    for extension in ("jpg", "jpeg", "webp", "png"):
        path = f"community/{map_name.lower()}.{extension}"
        if finders.find(path):
            return path
    return ""
