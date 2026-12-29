from django import template

from oldp.apps.lib.html_sanitizer import SanitizedHtml, sanitize_html_safe

register = template.Library()


@register.filter(name="sanitize_html", is_safe=True)
def sanitize_html(value):
    """Sanitize untrusted HTML and mark the result safe for rendering.

    Drop-in replacement for wrapping ingested case/law content in
    ``{% autoescape off %}``: it strips any stored ``<script>``/``onerror``/
    ``onclick``/``javascript:`` payload before rendering while preserving
    legitimate markup and the reference/annotation markers.

    A value that a view sanitized already with ``sanitize_html_safe`` is
    returned as it is.

    Usage: ``{{ content|sanitize_html }}``
    """
    if isinstance(value, SanitizedHtml):
        # Sanitized by the view already (and possibly cached that way).
        return value
    return sanitize_html_safe(value)
