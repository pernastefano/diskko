"""A folder of the network against the tracks the album should have."""

from app.services.candidate_compare import compare


def track(n, title, seconds=None):
    return {"title": title, "number": str(n), "position": n, "disc": 1, "seconds": seconds}


def file(name, length=None, size=1_000_000):
    return {"filename": f"@@x\\Music\\Album\\{name}", "size": size, "length": length}


TRACKS = [track(1, "Bad", 247), track(2, "The Way You Make Me Feel", 299), track(3, "Speed Demon")]


def test_files_are_paired_with_the_tracks_whatever_the_way_they_are_named():
    files = [
        file("01 - Bad.flac", 247),
        file("02. Michael Jackson - The Way You Make Me Feel.flac"),
        file("03_Speed_Demon.mp3"),
    ]
    result = compare(files, TRACKS)
    assert (result.found, result.total) == (3, 3) and result.extra == []
    assert [r.file["filename"].split("\\")[-1] for r in result.rows] == [
        f["filename"].split("\\")[-1] for f in files
    ]


def test_a_missing_track_and_an_extra_file_are_told_apart():
    files = [
        file("01 Bad.flac"),
        file("02 The Way You Make Me Feel.flac"),
        file("99 Hidden Thing.flac"),
    ]
    result = compare(files, TRACKS)
    assert (result.found, result.total) == (2, 3)
    assert result.rows[2].file is None  # Speed Demon has no file
    assert [f["filename"].split("\\")[-1] for f in result.extra] == ["99 Hidden Thing.flac"]


def test_one_file_stands_for_one_track_only():
    twice = [track(1, "Bad"), track(2, "Bad (Reprise)")]
    result = compare([file("01 Bad.flac")], twice)
    assert result.found == 1 and [r.file is not None for r in result.rows] == [True, False]


def test_nothing_is_paired_by_chance():
    result = compare([file("01 Completely Different.flac")], TRACKS)
    assert result.found == 0 and len(result.extra) == 1
