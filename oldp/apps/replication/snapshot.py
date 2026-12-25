"""The files of a snapshot and its manifest.

A snapshot is a directory::

    manifest.json
    rows/<table>.jsonl.gz        one record per line (see ``rows``)
    tombstones/<table>.pks.gz    one primary key per line: rows to remove
    accepted/<table>.pks.gz      all public primary keys of a parent model

A *full* snapshot has every public row and no tombstones. A *delta* has the
rows that changed since the snapshot before it.

``manifest.json`` names every file with its SHA-256, so a signature over the
manifest alone covers the whole snapshot. Signing and transport are the
deployment's business; this module only writes and checks the files.
"""

import gzip
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

FORMAT = 1
MANIFEST = "manifest.json"
FULL = "full"
DELTA = "delta"


class SnapshotError(Exception):
    """A snapshot cannot be written, or must not be applied."""


def rows_file(table: str) -> str:
    """Name of the file with the records of a table."""
    return f"rows/{table}.jsonl.gz"


def tombstones_file(table: str) -> str:
    """Name of the file with the primary keys to remove from a table."""
    return f"tombstones/{table}.pks.gz"


def accepted_file(table: str) -> str:
    """Name of the file with all public primary keys of a parent table."""
    return f"accepted/{table}.pks.gz"


def sha256_of(path: Path) -> str:
    """SHA-256 of a file, as hex."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class LineFile:
    """A gzipped text file that is created with its first line."""

    def __init__(self, directory: Path, name: str):
        self.name = name
        self.path = directory / name
        self.lines = 0
        self._handle = None

    def write(self, line: str) -> None:
        """Append one line."""
        if self._handle is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # mtime=0: the same content gives the same file and hash.
            raw = open(self.path, "wb")
            self._handle = gzip.GzipFile(fileobj=raw, mode="wb", mtime=0)
            self._raw = raw
        self._handle.write(line.encode("utf-8"))
        self._handle.write(b"\n")
        self.lines += 1

    def close(self) -> dict | None:
        """Close the file. Returns its manifest entry, None if it is empty."""
        if self._handle is None:
            return None
        self._handle.close()
        self._raw.close()
        return {
            "sha256": sha256_of(self.path),
            "bytes": self.path.stat().st_size,
            "lines": self.lines,
        }


class SnapshotWriter:
    """Collects the files of a snapshot and writes the manifest last."""

    def __init__(self, directory):
        self.directory = Path(directory)
        if self.directory.exists() and any(self.directory.iterdir()):
            raise SnapshotError(f"{self.directory} is not empty.")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.files = {}

    def open(self, name: str) -> LineFile:
        """Start a file of the snapshot."""
        return LineFile(self.directory, name)

    def close(self, line_file: LineFile) -> int:
        """Finish a file and note it for the manifest. Returns its lines."""
        entry = line_file.close()
        if entry is not None:
            self.files[line_file.name] = entry
        return line_file.lines

    def write_manifest(self, manifest: dict) -> dict:
        """Write ``manifest.json`` with the file list added. Returns it."""
        manifest = {**manifest, "format": FORMAT, "files": self.files}
        path = self.directory / MANIFEST
        path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return manifest


def read_manifest(directory) -> dict:
    """Read and sanity-check the manifest of a snapshot directory.

    Raises:
        SnapshotError: If there is no readable manifest of a known format.
    """
    path = Path(directory) / MANIFEST
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SnapshotError(f"No readable manifest in {directory}: {error}") from error
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise SnapshotError(
            f"{path} has format {manifest.get('format')!r}; this version "
            f"reads format {FORMAT}."
        )
    for key in ("kind", "lineage", "sequence", "files", "tables", "parents"):
        if key not in manifest:
            raise SnapshotError(f"{path} lacks {key!r}.")
    return manifest


def verify_files(directory, manifest: dict) -> None:
    """Check that the directory holds exactly the files of the manifest.

    Raises:
        SnapshotError: For a missing file, a file with another hash, a file
            name that leaves the directory, or a data file the manifest
            does not list.
    """
    root = Path(directory).resolve()
    for name, entry in manifest["files"].items():
        path = (root / name).resolve()
        if root not in path.parents:
            raise SnapshotError(f"File name {name!r} leaves the snapshot directory.")
        if not path.is_file():
            raise SnapshotError(f"{name} is listed in the manifest but missing.")
        if sha256_of(path) != entry["sha256"]:
            raise SnapshotError(f"{name} does not match the hash in the manifest.")
    for folder in ("rows", "tombstones", "accepted"):
        for path in sorted((root / folder).glob("*")):
            name = f"{folder}/{path.name}"
            if name not in manifest["files"]:
                raise SnapshotError(f"{name} is not listed in the manifest.")


def read_lines(directory, name: str) -> Iterator[str]:
    """Yield the lines of a snapshot file, without line ends."""
    with gzip.open(Path(directory) / name, "rt", encoding="utf-8") as handle:
        for line in handle:
            yield line.rstrip("\n")


def read_records(directory, manifest: dict, table: str) -> Iterator[dict]:
    """Yield the records of a table; nothing if the snapshot has none."""
    name = rows_file(table)
    if name in manifest["files"]:
        for line in read_lines(directory, name):
            yield json.loads(line)


def read_pks(directory, manifest: dict, name: str) -> Iterator[int]:
    """Yield the primary keys of a ``.pks.gz`` file; nothing if it is absent."""
    if name in manifest["files"]:
        for line in read_lines(directory, name):
            yield int(line)
