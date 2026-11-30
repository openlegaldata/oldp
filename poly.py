"""sphinx-polyversion configuration.

Builds the docs for the `main` branch and every `vX.Y[.Z...]` release tag
into a single multi-version site under ``docs/_build/html``.

Each revision is built using the *parent* Python environment — no per-revision
venv is created, so the runner must already have ``sphinx``, ``sphinx-rtd-theme``
and ``myst-parser`` installed (see the ``[docs]`` extras in ``pyproject.toml``).
"""

import asyncio
import logging
from pathlib import Path
from subprocess import CalledProcessError

from sphinx_polyversion import apply_overrides
from sphinx_polyversion.driver import DefaultDriver
from sphinx_polyversion.environment import Environment
from sphinx_polyversion.git import Git, file_predicate, refs_by_type
from sphinx_polyversion.sphinx import SphinxBuilder

#: Regex matching branches to build docs for.
BRANCH_REGEX = r"^main$"

#: Regex matching tags to build docs for (matches v0.9.13, v1.0, v1.2.3-rc1, ...).
TAG_REGEX = r"^v\d+\.\d+.*$"

#: Output directory relative to the repo root.
OUTPUT_DIR = "docs/_build/html"

#: Sphinx source directory.
SOURCE_DIR = "docs"

#: Extra arguments for ``sphinx-build``.
SPHINX_ARGS: list[str] = []


def _default(revisions):
    """Landing target: prefer `main`, else the most recently dated tag."""
    branches, tags = refs_by_type(revisions)
    for branch in branches:
        if branch.name == "main":
            return branch
    if tags:
        return max(tags, key=lambda r: r.date)
    if branches:
        return max(branches, key=lambda r: r.date)
    return None


def data(driver, rev, env):
    """Variables exposed to per-version Sphinx templates."""
    revisions = driver.targets
    branches, tags = refs_by_type(revisions)
    return {
        "current": rev,
        "tags": tags,
        "branches": branches,
        "revisions": revisions,
        "latest": _default(revisions) or rev,
    }


def root_data(driver):
    """Variables exposed to the root ``index.html`` template (landing page)."""
    revisions = driver.builds
    return {"revisions": revisions, "latest": _default(revisions)}


#: How often a failed revision checkout is retried.
CHECKOUT_ATTEMPTS = 3

logger = logging.getLogger(__name__)


class SerialGit(Git):
    """``Git`` that checks out one revision at a time and retries on failure.

    sphinx-polyversion builds all revisions concurrently. In 3.0 each checkout
    runs ``git worktree add`` and later ``git worktree remove`` against the
    same repository, and these git calls race with each other: on CI one
    ``worktree add`` occasionally exits with status 128 and the whole build
    fails (seen on the v0.16.7 tag run while the main run of the same commit
    passed). The copy step inside the checkout is synchronous anyway, so
    serializing checkouts costs next to nothing; the Sphinx builds still run
    in parallel.
    """

    _lock: asyncio.Lock | None = None

    async def checkout(self, root, dest, revision):
        if SerialGit._lock is None:
            SerialGit._lock = asyncio.Lock()
        async with SerialGit._lock:
            for attempt in range(1, CHECKOUT_ATTEMPTS + 1):
                try:
                    return await super().checkout(root, dest, revision)
                except CalledProcessError as e:
                    stderr = (e.stderr or b"").decode(errors="replace").strip()
                    if attempt == CHECKOUT_ATTEMPTS:
                        logger.error("checkout of %s failed: %s", revision, stderr)
                        raise
                    logger.warning(
                        "checkout of %s failed (attempt %d): %s",
                        revision,
                        attempt,
                        stderr,
                    )
                    await asyncio.sleep(attempt)


# Allow CLI overrides (e.g. `sphinx-polyversion poly.py -o OUTPUT_DIR=...`).
apply_overrides(globals())

root = Git.root(Path(__file__).parent)
src = Path(SOURCE_DIR)

DefaultDriver(
    root,
    OUTPUT_DIR,
    vcs=SerialGit(
        branch_regex=BRANCH_REGEX,
        tag_regex=TAG_REGEX,
        # sphinx-polyversion 3.0 dropped `buffer_size` (switched to `git worktree
        # add --detach` for revision checkout). Keep this constructor call
        # compatible with the version range in pyproject.toml (>=2.0.0).
        predicate=file_predicate([src]),
    ),
    builder=SphinxBuilder(src, args=SPHINX_ARGS),
    env=Environment.factory(),
    template_dir=root / "docs" / "templates",
    data_factory=data,
    root_data_factory=root_data,
).run()
