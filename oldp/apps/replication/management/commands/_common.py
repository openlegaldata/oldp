"""Shared by the replication commands: output of a result as JSON."""

import json
from pathlib import Path


def write_summary(command, summary: dict, summary_file: str | None) -> None:
    """Print a result as JSON and, if asked, write it to a file as well.

    The file is written to a temporary name first, so a reader never sees
    half of it.
    """
    text = json.dumps(summary, indent=2, sort_keys=True, default=str)
    if summary_file:
        path = Path(summary_file)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(text + "\n", encoding="utf-8")
        temporary.replace(path)
    command.stdout.write(text)


def manifest_summary(manifest: dict) -> dict:
    """The part of a manifest worth printing after an export."""
    tables = manifest["tables"]
    return {
        "kind": manifest["kind"],
        "lineage": manifest["lineage"],
        "sequence": manifest["sequence"],
        "export_id": manifest["export_id"],
        "snapshot_time": manifest["snapshot_time"],
        "rows": {t: e["rows"] for t, e in tables.items() if e["rows"]},
        "tombstones": {
            t: e["tombstones"] for t, e in tables.items() if e["tombstones"]
        },
        "parents": {t: e["count"] for t, e in manifest["parents"].items()},
        "dangling": manifest["dangling"],
        "placeholders": manifest["placeholders"],
        "files": len(manifest["files"]),
        "bytes": sum(entry["bytes"] for entry in manifest["files"].values()),
    }
