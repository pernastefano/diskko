"""The rows of the "files against tracks" tables of the request page, in one shape.

A folder found on the network (compared with the tracks of the album) and the files that were
downloaded (paired with a release) are shown by the same table: on the left the file (its name,
then format and size, and its length), on the right the track the release expects (number, title,
length). A track no file stands for, and a file no track stands for, say so. Pure: no I/O.
"""

import re
from typing import Any

LENGTH_SLACK = 3  # seconds from which a length is a sign of another edition


def _name(filename: str) -> str:
    return re.split(r"[\\/]", filename)[-1]


def _info(ext: str, size: int | None, bit_rate: int | None = None) -> str:
    parts = [ext.upper()] if ext else []
    if bit_rate:
        parts.append(f"{bit_rate} kbps")
    if size:
        parts.append(f"{size / 1048576:.1f} MB")
    return " · ".join(parts)


def _remote_file(f: dict[str, Any]) -> dict[str, Any]:
    """A file of a folder found on the network."""
    name = _name(f["filename"])
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    prefix = f"{f['subdir']} / " if f.get("subdir") else ""
    return {
        "number": None,  # the name carries its own number
        "name": prefix + name,
        "seconds": f.get("length"),
        "info": _info(ext, f.get("size"), f.get("bit_rate")),
    }


def _local_file(f: dict[str, Any]) -> dict[str, Any]:
    """A file that was downloaded (the state a download waiting for the user keeps)."""
    track_no = f.get("track_no")
    return {
        "number": str(track_no) if track_no else None,
        "name": f["name"].split("/")[-1],
        "seconds": f.get("seconds"),
        "info": _info(f.get("ext") or "", f.get("size")),
    }


def _track(t: dict[str, Any], multi_disc: bool = False) -> dict[str, Any]:
    number = t.get("number") or t.get("position")
    prefix = f"{t['disc']}-" if multi_disc and t.get("disc") else ""
    return {"number": f"{prefix}{number}", "title": t["title"], "seconds": t.get("seconds")}


def _far(file: dict[str, Any] | None, track: dict[str, Any] | None) -> bool:
    return bool(
        file
        and track
        and file["seconds"]
        and track["seconds"]
        and abs(file["seconds"] - track["seconds"]) > LENGTH_SLACK
    )


def _row(file: dict | None, track: dict | None) -> dict[str, Any]:
    return {"file": file, "track": track, "far": _far(file, track), "paired": bool(file and track)}


def from_comparison(comparison) -> list[dict[str, Any]]:
    """The rows of a folder compared with the tracks of the album: a row per track (with its file
    or none), then the files that are none of the tracks."""
    rows = [
        _row(_remote_file(r.file) if r.file else None, _track(r.track)) for r in comparison.rows
    ]
    rows += [_row(_remote_file(f), None) for f in comparison.extra]
    return rows


def from_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A folder whose tracks are not known: the files alone."""
    return [_row(_remote_file(f), None) | {"alone": True} for f in files]


def from_side_by_side(rows: list[dict[str, Any]], multi_disc: bool = False) -> list[dict[str, Any]]:
    """The rows of `reconcile.side_by_side` (downloaded files against a release)."""
    return [
        _row(
            _local_file(r["file"]) if r["file"] else None,
            _track(r["track"], multi_disc) if r["track"] else None,
        )
        for r in rows
    ]
