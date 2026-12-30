"""The theme of the replica layout: stylesheet view, check and context.

See ``oldp.utils.theme`` for the values and docs/replica.md, "Theme".
"""

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core import checks
from django.http import HttpResponse
from django.urls import NoReverseMatch, reverse
from django.views.decorators.http import require_safe

from oldp.utils.theme import (
    color_problems,
    compile_problems,
    compiler_missing,
    directory_problems,
    file_problems,
    scheme_problems,
    scss_problems,
    theme_css,
    theme_version,
)

# A stylesheet requested with its fingerprint never changes under that URL.
IMMUTABLE = "public, max-age=31536000, immutable"
SHORT = "public, max-age=300"


@require_safe
def theme_css_view(request):
    """Serve the configured look as CSS custom properties.

    Compiled from the theme's SCSS (``oldp.utils.theme.theme_css``).

    The layout links the stylesheet with its fingerprint (``?v=...``), so a
    browser may keep it for good: other colours give another URL.
    """
    current = request.GET.get("v") == theme_version(settings)
    response = HttpResponse(theme_css(settings), content_type="text/css; charset=utf-8")
    response["Cache-Control"] = IMMUTABLE if current else SHORT
    response["X-Content-Type-Options"] = "nosniff"
    return response


def theme_context() -> dict:
    """Return the template variables of the theme.

    Returns:
        ``theme_css_url`` (empty where the stylesheet is not routed),
        ``theme_logo``, ``theme_favicon`` and ``theme_custom_css`` (static
        paths, or empty), and ``theme_show_title`` (whether the site title
        stands next to the logo).
    """
    try:
        url = f"{reverse('theme_css')}?v={theme_version(settings)}"
    except NoReverseMatch:
        url = ""
    return {
        "theme_css_url": url,
        "theme_logo": settings.THEME_LOGO,
        "theme_show_title": settings.THEME_SHOW_TITLE,
        "theme_favicon": settings.THEME_FAVICON,
        "theme_custom_css": settings.THEME_CUSTOM_CSS,
    }


def check_theme(app_configs, **kwargs):
    """System check: the theme settings are usable.

    Colours must be hex values, because they are written into a stylesheet.
    ``THEME_DIR`` and the files that the settings name must exist. Where
    the theme is in use (replica mode), its SCSS must compile; a missing
    Sass compiler is a warning, because the layout then falls back to its
    built-in shades.
    """
    problems = (
        color_problems(settings)
        + scheme_problems(settings)
        + directory_problems(settings)
        + scss_problems(settings)
        + file_problems(settings, lambda path: finders.find(path) is not None)
    )
    results = []
    if not problems and getattr(settings, "REPLICA_MODE", False):
        if compiler_missing(settings):
            results.append(
                checks.Warning(
                    f"No Sass compiler ({settings.THEME_SASS_COMMAND!r}) is "
                    "installed: /theme.css carries the base colours only, "
                    "without derived shades, gradients, the dark scheme or "
                    "the theme's own SCSS.",
                    id="oldp.theme.W001",
                )
            )
        else:
            problems = compile_problems(settings)
    return results + [
        checks.Error(problem, id=f"oldp.theme.E{number:03d}")
        for number, problem in enumerate(problems, start=1)
    ]
