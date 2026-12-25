"""The theme of the replica layout: values, validation and stylesheet.

A deployment in replica mode gives its pages their look without building an
image: colours, a logo, a favicon and an optional stylesheet are settings
(``THEME_*``), and ``THEME_DIR`` names a directory with templates and static
files that come before the ones shipped here. See docs/replica.md, "Theme".

This module has no Django imports, so that the settings can use it while
they are being loaded. The view, the system check and the template context
are in ``oldp.apps.lib.theme``.
"""

import hashlib
import os
import re

# Setting name -> CSS custom property of oldp/assets/static/css/replica.css.
COLOR_SETTINGS = {
    "THEME_PRIMARY_COLOR": "--theme-primary",
    "THEME_ACCENT_COLOR": "--theme-accent",
    "THEME_HEADER_BG": "--theme-header-bg",
    "THEME_HEADER_TEXT": "--theme-header-text",
}

# Settings that name a static file, e.g. "theme/logo.svg".
FILE_SETTINGS = ("THEME_LOGO", "THEME_FAVICON", "THEME_CUSTOM_CSS")

# The values are written into a stylesheet, so nothing but a hex colour is
# accepted: #rgb, #rrggbb or #rrggbbaa.
HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

# A static path: relative, no "..", no characters that need escaping in HTML.
STATIC_PATH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-/]*$")


def color_problems(source) -> list[str]:
    """Return what is wrong with the colour settings.

    Args:
        source: The settings, or a configuration class: any object with the
            ``THEME_*`` attributes.

    Returns:
        One message per invalid value; empty if all are hex colours.
    """
    problems = []
    for name in COLOR_SETTINGS:
        value = getattr(source, name, "")
        if not isinstance(value, str) or not HEX_COLOR.match(value):
            problems.append(
                f"{name} must be a hex colour such as #1f4e79, not {value!r}."
            )
    return problems


def directory_problems(source) -> list[str]:
    """Return what is wrong with ``THEME_DIR``.

    Args:
        source: The settings or a configuration class.

    Returns:
        A message if the directory is named but missing; else nothing.
    """
    theme_dir = getattr(source, "THEME_DIR", "")
    if theme_dir and not os.path.isdir(theme_dir):
        return [f"THEME_DIR names {theme_dir!r}, which is not a directory."]
    return []


def file_problems(source, exists) -> list[str]:
    """Return what is wrong with the settings that name a static file.

    Args:
        source: The settings or a configuration class.
        exists: Called with a static path; says whether a static file of
            that name can be found.

    Returns:
        One message per value that is no plain relative path or names a
        file that is not there.
    """
    problems = []
    for name in FILE_SETTINGS:
        value = getattr(source, name, "")
        if not value:
            continue
        if not isinstance(value, str) or not STATIC_PATH.match(value) or ".." in value:
            problems.append(
                f"{name} must be the path of a static file such as "
                f"'theme/logo.svg', not {value!r}."
            )
        elif not exists(value):
            problems.append(
                f"{name} names the static file {value!r}, which does not exist. "
                "Static files of a theme belong in THEME_DIR/static/."
            )
    return problems


def exists_in(directories):
    """Return a lookup for static files in a list of directories.

    Args:
        directories: Static directories, as in ``STATICFILES_DIRS``.

    Returns:
        A function for :func:`file_problems`.
    """

    def exists(path):
        return any(os.path.isfile(os.path.join(str(d), path)) for d in directories)

    return exists


def theme_css(source) -> str:
    """Return the stylesheet that carries the configured colours.

    Args:
        source: The settings. Their colours must be valid
            (:func:`color_problems`); an invalid one is left out, so that
            nothing but a checked value is ever written into the stylesheet.

    Returns:
        A ``:root`` rule that sets the custom properties the replica
        stylesheet uses.
    """
    lines = []
    for name, variable in COLOR_SETTINGS.items():
        value = getattr(source, name, "")
        if isinstance(value, str) and HEX_COLOR.match(value):
            lines.append(f"    {variable}: {value.lower()};")
    return ":root {\n" + "\n".join(lines) + "\n}\n"


def theme_version(source) -> str:
    """Return a short fingerprint of the stylesheet, for its URL."""
    return hashlib.sha256(theme_css(source).encode()).hexdigest()[:12]
