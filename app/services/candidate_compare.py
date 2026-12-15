"""A folder found on the network against the tracks the album should have.

The files of a candidate (their names, lengths) are paired with the tracks of the MusicBrainz
release the album is known by, so the page can show what the folder holds, what it lacks and what
it adds. Pure: no disk, no network.
"""

import re
from dataclasses import dataclass
from typing import Any

from rapidfuzz import fuzz

from app.services.library.grouping import name_key

MIN_PAIR = 70.0  # score (0-100) from which a file is taken for a track
NUMBER_BONUS = 12.0  # the number at the start of the name is the track's number
LENGTH_BONUS = 8.0  # the lengths agree within a few seconds
LENGTH_SLACK = 4  # seconds

_LEADING = re.compile(r"^\s*(?:cd|disc)?\s*\d{1,2}\s*[-_.)\s]+\s*", re.IGNORECASE)
_NUMBER = re.compile(r"^\s*(?:cd|disc)?\s*(\d{1,3})\b", re.IGNORECASE)


@dataclass
class Row:
    """One line of the comparison: an expected track and the file standing for it (or None)."""

    track: dict[str, Any]
    file: dict[str, Any] | None
    score: float = 0.0


@dataclass
class Comparison:
    rows: list[Row]
    extra: list[dict[str, Any]]  # files no track stands for

    @property
    def found(self) -> int:
        return sum(1 for r in self.rows if r.file is not None)

    @property
    def total(self) -> int:
        return len(self.rows)


def _base(filename: str) -> str:
    name = re.split(r"[\\/]", filename)[-1]
    return name.rsplit(".", 1)[0] if "." in name else name


def _title_key(filename: str) -> str:
    """What the name says of the title: no extension, no track number in front."""
    base = _base(filename)
    stripped = _LEADING.sub("", base) or base
    return name_key(stripped)


def _leading_number(filename: str) -> int | None:
    match = _NUMBER.match(_base(filename))
    return int(match.group(1)) if match else None


def _score(track: dict, file: dict) -> float:
    title = name_key(track["title"])
    named = _title_key(file["filename"])
    if not title or not named:
        return 0.0
    # the name usually carries the artist too ("Michael Jackson - Bad"): the title may be a part
    score = max(
        fuzz.ratio(title, named), fuzz.partial_ratio(title, named) * 0.95 if len(title) >= 4 else 0
    )
    if score < MIN_PAIR - NUMBER_BONUS:
        return 0.0
    number = _leading_number(file["filename"])
    if number is not None and str(number) == str(track.get("number") or track.get("position")):
        score += NUMBER_BONUS
    if (
        track.get("seconds")
        and file.get("length")
        and abs(track["seconds"] - file["length"]) <= LENGTH_SLACK
    ):
        score += LENGTH_BONUS
    return score


def compare(files: list[dict], tracks: list[dict]) -> Comparison:
    """Pair the files with the tracks, one to one, the best pairs first. `files` are dicts with
    `filename` and (optionally) `length`; `tracks` have `title`, `number`/`position` and
    (optionally) `seconds`."""
    scored = sorted(
        (
            (score, ti, fi)
            for ti, track in enumerate(tracks)
            for fi, file in enumerate(files)
            if (score := _score(track, file)) >= MIN_PAIR
        ),
        key=lambda s: (-s[0], s[1], s[2]),
    )
    by_track: dict[int, tuple[int, float]] = {}
    used: set[int] = set()
    for score, ti, fi in scored:
        if ti in by_track or fi in used:
            continue
        by_track[ti] = (fi, score)
        used.add(fi)
    rows = [
        Row(
            track, files[by_track[ti][0]] if ti in by_track else None, by_track.get(ti, (0, 0.0))[1]
        )
        for ti, track in enumerate(tracks)
    ]
    extra = [f for fi, f in enumerate(files) if fi not in used]
    return Comparison(rows, extra)
