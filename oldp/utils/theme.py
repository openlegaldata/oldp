"""The theme of the replica layout: values, validation and stylesheet.

A deployment in replica mode gives its pages their look without building an
image: colours, a colour scheme, a logo, a favicon and optional stylesheets
are settings (``THEME_*``), and ``THEME_DIR`` names a directory with
templates, static files and SCSS that come before the ones shipped here.
See docs/replica.md, "Theme".

The stylesheet ``/theme.css`` is compiled from SCSS: the module
``scss/replica/_palette.scss`` derives the layout's custom properties
(shades, borders, gradients, a dark variant) from the base colours, and a
theme's own SCSS file (``THEME_SCSS``) can follow it. Where no Sass compiler
is installed, the stylesheet carries the base colours only and the layout
uses its built-in shades.

This module has no Django imports, so that the settings can use it while
they are being loaded. The view, the system check and the template context
are in ``oldp.apps.lib.theme``.
"""

import hashlib
import logging
import os
import re
import shutil
import subprocess

logger = logging.getLogger(__name__)

# Setting name -> CSS custom property of oldp/assets/static/css/replica.css
# and, without the dashes, variable of scss/replica/_palette.scss.
COLOR_SETTINGS = {
    "THEME_PRIMARY_COLOR": "--theme-primary",
    "THEME_ACCENT_COLOR": "--theme-accent",
    "THEME_HEADER_BG": "--theme-header-bg",
    "THEME_HEADER_TEXT": "--theme-header-text",
    "THEME_PAGE_BG": "--theme-page",
    "THEME_TEXT_COLOR": "--theme-text",
}

# Setting name -> variable of the palette module.
SCSS_COLOR_VARIABLES = {
    "THEME_PRIMARY_COLOR": "primary",
    "THEME_ACCENT_COLOR": "accent",
    "THEME_HEADER_BG": "header-bg",
    "THEME_HEADER_TEXT": "header-text",
    "THEME_PAGE_BG": "page-bg",
    "THEME_TEXT_COLOR": "text",
}

COLOR_SCHEMES = ("light", "dark", "auto")

#: Directory with the SCSS shipped here (``replica/_palette.scss``).
SCSS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "assets",
    "static",
    "scss",
)

#: A colour is "dark" (carries white text) below this relative luminance.
DARK_BELOW = 0.36

# How long the compiler may take.
SASS_TIMEOUT = 30

# Settings that name a static file, e.g. "theme/logo.svg".
FILE_SETTINGS = ("THEME_LOGO", "THEME_FAVICON", "THEME_CUSTOM_CSS")

# The values are written into a stylesheet, so nothing but a hex colour is
# accepted: #rgb, #rrggbb or #rrggbbaa.
HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

# A static path: relative, no "..", no characters that need escaping in HTML.
STATIC_PATH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-/]*$")

# An SCSS file below THEME_DIR/scss, named as Sass imports it: no extension.
SCSS_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-/]*$")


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


def scheme_problems(source) -> list[str]:
    """Return what is wrong with ``THEME_COLOR_SCHEME``.

    Args:
        source: The settings or a configuration class.

    Returns:
        A message if the value is none of light, dark and auto.
    """
    value = getattr(source, "THEME_COLOR_SCHEME", "light")
    if value not in COLOR_SCHEMES:
        return [
            "THEME_COLOR_SCHEME must be one of "
            f"{', '.join(COLOR_SCHEMES)}, not {value!r}."
        ]
    return []


def scss_file(source) -> str:
    """Return the path of the theme's own SCSS file, or ``""``.

    ``THEME_SCSS`` names it as Sass imports it, relative to
    ``THEME_DIR/scss``: ``theme`` is ``theme.scss`` or ``_theme.scss``.
    """
    name = getattr(source, "THEME_SCSS", "")
    theme_dir = getattr(source, "THEME_DIR", "")
    if not name or not theme_dir or not SCSS_NAME.match(str(name)):
        return ""
    folder, _, base = str(name).rpartition("/")
    for candidate in (f"{base}.scss", f"_{base}.scss"):
        path = os.path.join(theme_dir, "scss", folder, candidate)
        if os.path.isfile(path):
            return path
    return ""


def scss_problems(source) -> list[str]:
    """Return what is wrong with ``THEME_SCSS``.

    Args:
        source: The settings or a configuration class.

    Returns:
        A message if the value is no plain name or names no file.
    """
    name = getattr(source, "THEME_SCSS", "")
    if not name:
        return []
    if not isinstance(name, str) or not SCSS_NAME.match(name):
        return [
            "THEME_SCSS must name an SCSS file below THEME_DIR/scss without "
            f"its extension, such as 'theme', not {name!r}."
        ]
    if not scss_file(source):
        return [
            f"THEME_SCSS names {name!r}, but THEME_DIR/scss has no "
            f"{name}.scss. The file belongs in the theme directory."
        ]
    return []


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


def plain_css(source) -> str:
    """Return a stylesheet with the base colours only, without compiling.

    Args:
        source: The settings. Their colours must be valid
            (:func:`color_problems`); an invalid one is left out, so that
            nothing but a checked value is ever written into the stylesheet.

    Returns:
        A ``:root`` rule that sets the custom properties of the base
        colours. The layout's stylesheet has shades of its own for them.
    """
    lines = []
    for name, variable in COLOR_SETTINGS.items():
        value = getattr(source, name, "")
        if isinstance(value, str) and HEX_COLOR.match(value):
            lines.append(f"    {variable}: {value.lower()};")
    return ":root {\n" + "\n".join(lines) + "\n}\n"


def relative_luminance(color: str) -> float:
    """Return the relative luminance (WCAG) of a hex colour, 0 to 1."""
    digits = color.lstrip("#")
    if len(digits) in (3, 4):
        digits = "".join(2 * digit for digit in digits)
    channels = []
    for position in (0, 2, 4):
        value = int(digits[position : position + 2], 16) / 255
        channels.append(
            value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        )
    red, green, blue = channels
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def is_dark(color: str) -> bool:
    """Whether white text reads better on ``color`` than dark text."""
    return relative_luminance(color) < DARK_BELOW


def scss_variables(source) -> dict[str, str]:
    """Return the variables the palette module is compiled with.

    Args:
        source: The settings or a configuration class.

    Returns:
        Variable name -> SCSS value. Only checked values get in: hex
        colours, booleans and one of the scheme names. An invalid setting
        is left out, so the module's default applies.
    """
    variables = {}
    for name, variable in SCSS_COLOR_VARIABLES.items():
        value = getattr(source, name, "")
        if isinstance(value, str) and HEX_COLOR.match(value):
            variables[variable] = value.lower()
    for variable in ("primary", "accent"):
        if variable in variables:
            dark = is_dark(variables[variable])
            variables[f"{variable}-is-dark"] = "true" if dark else "false"
    gradient = getattr(source, "THEME_GRADIENT", True)
    variables["gradient"] = "true" if gradient else "false"
    scheme = getattr(source, "THEME_COLOR_SCHEME", "light")
    if scheme in COLOR_SCHEMES:
        variables["scheme"] = scheme
    return variables


def scss_entry(source) -> str:
    """Return the SCSS source that is compiled into the stylesheet.

    It loads the palette module with the settings as its variables and then
    the theme's own SCSS file, if ``THEME_SCSS`` names one.
    """
    configuration = ", ".join(
        f"${name}: {value}" for name, value in scss_variables(source).items()
    )
    lines = [f'@use "replica/palette" with ({configuration});']
    if scss_file(source):
        lines.append(f'@use "{source.THEME_SCSS}";')
    return "\n".join(lines) + "\n"


def scss_load_paths(source) -> list[str]:
    """Return where the compiler looks for modules: here, then the theme."""
    paths = [SCSS_DIR]
    theme_dir = getattr(source, "THEME_DIR", "")
    if theme_dir and os.path.isdir(os.path.join(theme_dir, "scss")):
        paths.append(os.path.join(theme_dir, "scss"))
    return paths


def sass_command(source) -> str:
    """Return the path of the Sass compiler, or ``""`` if there is none."""
    command = getattr(source, "THEME_SASS_COMMAND", "sass") or ""
    return shutil.which(command) or ""


class ThemeCompileError(Exception):
    """The Sass compiler refused the theme's SCSS."""


def compile_scss(source) -> str:
    """Compile the theme's SCSS into a stylesheet.

    Args:
        source: The settings or a configuration class.

    Returns:
        The stylesheet, or ``""`` if no Sass compiler is installed.

    Raises:
        ThemeCompileError: If the compiler fails; the message carries what
            it printed.
    """
    command = sass_command(source)
    if not command:
        return ""
    arguments = [command, "--stdin", "--style=compressed", "--quiet"]
    arguments += [f"--load-path={path}" for path in scss_load_paths(source)]
    try:
        result = subprocess.run(  # noqa: S603 - fixed arguments, no shell
            arguments,
            input=scss_entry(source),
            capture_output=True,
            text=True,
            timeout=SASS_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ThemeCompileError(f"{command}: {error}") from error
    if result.returncode != 0:
        raise ThemeCompileError(result.stderr.strip() or f"exit {result.returncode}")
    return result.stdout


#: The settings the stylesheet depends on.
INPUT_SETTINGS = (
    *COLOR_SETTINGS,
    "THEME_GRADIENT",
    "THEME_COLOR_SCHEME",
    "THEME_DIR",
    "THEME_SCSS",
    "THEME_SASS_COMMAND",
)

# Values of INPUT_SETTINGS -> fingerprint. The files are read once per
# process and set of values: a changed SCSS file needs a restart.
_fingerprints: dict[tuple, str] = {}


def _fingerprint(source) -> str:
    """Identify the stylesheet's inputs: settings, compiler and SCSS files."""
    values = tuple(str(getattr(source, name, "")) for name in INPUT_SETTINGS)
    if values not in _fingerprints:
        _fingerprints[values] = _read_fingerprint(source)
    return _fingerprints[values]


def reset_cache():
    """Forget the compiled stylesheets (for tests that change SCSS files)."""
    _fingerprints.clear()
    _compiled.clear()


def _read_fingerprint(source) -> str:
    digest = hashlib.sha256()
    digest.update(plain_css(source).encode())
    digest.update(scss_entry(source).encode())
    digest.update(sass_command(source).encode())
    files = [os.path.join(SCSS_DIR, "replica", "_palette.scss")]
    theme_scss = os.path.join(getattr(source, "THEME_DIR", "") or "", "scss")
    if scss_file(source):
        for folder, _dirs, names in sorted(os.walk(theme_scss)):
            files += [os.path.join(folder, name) for name in sorted(names)]
    for path in files:
        try:
            with open(path, "rb") as handle:
                digest.update(handle.read())
        except OSError:
            digest.update(b"missing")
    return digest.hexdigest()


# Fingerprint -> stylesheet. A process compiles each set of inputs once.
_compiled: dict[str, str] = {}


def theme_css(source) -> str:
    """Return the stylesheet that carries the configured look.

    Compiled from SCSS once per process and set of inputs. If no compiler
    is installed or it fails, the stylesheet carries the base colours only
    (:func:`plain_css`); a failure is logged, and the system check reports
    it (``oldp.apps.lib.theme.check_theme``).

    Args:
        source: The settings.

    Returns:
        The CSS text of ``/theme.css``.
    """
    key = _fingerprint(source)
    if key not in _compiled:
        try:
            css = compile_scss(source)
        except ThemeCompileError as error:
            logger.error("theme_scss_failed %s", str(error).splitlines()[0])
            css = ""
        _compiled[key] = css or plain_css(source)
    return _compiled[key]


def compile_problems(source) -> list[str]:
    """Return why the theme's SCSS does not compile; empty if it does.

    No compiler is no problem here: the stylesheet then carries the base
    colours only (see :func:`compiler_missing`).
    """
    try:
        compile_scss(source)
    except ThemeCompileError as error:
        return [f"The theme's SCSS does not compile: {error}"]
    return []


def compiler_missing(source) -> bool:
    """Whether the Sass compiler named by ``THEME_SASS_COMMAND`` is absent."""
    return not sass_command(source)


def theme_version(source) -> str:
    """Return a short fingerprint of the stylesheet, for its URL."""
    return hashlib.sha256(theme_css(source).encode()).hexdigest()[:12]
