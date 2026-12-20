"""The request page as it is asked for: the header (album, artist, year, state, cancel), the
candidates with their own state, the search by hand, and the shared table of files against
tracks; on the desktop and on the phone."""

from app.services import downloads as svc
from app.services.candidate_compare import Comparison, Row
from app.web import pairing
from tests import test_requests_pages as pages
from tests.conftest import post
from tests.test_requests_pages import (
    HX,
    downloading,
    known_tracks,
    request_it,
    requests_in,
    with_candidates,
)

settings = pages.settings  # the fixtures of the request pages
album_ids = pages.album_ids

# ------------------------------------------------------------------ the rows of the table


def test_a_folder_compared_with_the_album_gives_one_row_per_track_then_the_extra_files():
    track = {"title": "Opening", "number": "1", "position": 1, "seconds": 180}
    file = {"filename": "x\\01 Opening.flac", "length": 190, "size": 3 * 1048576, "bit_rate": 900}
    stray = {"filename": "x\\cover.flac", "length": None, "size": 1048576}
    missing = {"title": "Closer", "number": "2", "position": 2, "seconds": 200}
    cmp = Comparison([Row(track, file), Row(missing, None)], [stray])
    rows = pairing.from_comparison(cmp)
    assert [r["paired"] for r in rows] == [True, False, False]
    first = rows[0]
    assert first["file"]["name"] == "01 Opening.flac" and first["file"]["seconds"] == 190
    assert first["file"]["info"] == "FLAC · 900 kbps · 3.0 MB"
    assert first["track"]["number"] == "1" and first["track"]["title"] == "Opening"
    assert first["far"]  # 10 seconds off: another edition, perhaps
    assert rows[1]["file"] is None and rows[1]["track"]["title"] == "Closer"
    assert rows[2]["track"] is None and rows[2]["file"]["name"] == "cover.flac"


def test_downloaded_files_keep_the_number_from_their_tags():
    files = [{"name": "a/b.flac", "track_no": 7, "seconds": 61, "size": 2097152, "ext": "flac"}]
    track = {"title": "T", "number": "7", "position": 7, "disc": 1, "seconds": 60}
    rows = pairing.from_side_by_side(
        [{"kind": "paired", "file": files[0], "track": track}], multi_disc=True
    )
    assert rows[0]["file"] == {
        "number": "7",
        "name": "b.flac",
        "seconds": 61,
        "info": "FLAC · 2.0 MB",
    }
    assert rows[0]["track"]["number"] == "1-7" and not rows[0]["far"]


# ------------------------------------------------------------------------- the header


def test_the_header_has_album_artist_year_state_and_the_cancel_button(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    for url in (f"/requests/{req.id}", f"/m/requests/{req.id}"):
        html = admin_client.get(url).text
        head = html.split("data-request-header", 1)[1].split("</header>", 1)[0]
        assert "Lady Soul" in head and "Aretha Franklin" in head and "1968" in head
        assert 'data-request-status="queued"' in head and "data-cancel" in head
        assert head.index("data-album-title") < head.index("data-request-state")
    assert 'action="/m/requests/1/cancel"' in admin_client.get(f"/m/requests/{req.id}").text
    svc.cancel_request(db, req)
    db.commit()
    assert "data-cancel" not in admin_client.get(f"/requests/{req.id}").text


# --------------------------------------------------------------------- the candidates


def test_only_the_candidate_that_downloads_shows_its_state_and_the_others_nothing(
    admin_client, db, album_ids
):
    rid = downloading(db, album_ids, admin_client)
    for url in (f"/requests/{rid}", f"/m/requests/{rid}"):
        html = admin_client.get(url).text
        assert "data-stop-download" in html and "data-choose" not in html
        assert html.count("data-candidate-state") == 3  # the cell is there, empty for the others
        first = html.split('data-candidate-group="0"', 1)[1].split('data-candidate-group="1"', 1)[0]
        assert "Downloading" in first and 'role="progressbar"' in first
        second = html.split('data-candidate-group="1"', 1)[1]
        assert 'role="progressbar"' not in second and "free slot" not in second
    assert "data-network-search" not in admin_client.get(f"/requests/{rid}").text


def test_a_stopped_download_offers_every_candidate_with_its_slots_and_queue(
    admin_client, db, album_ids
):
    rid = downloading(db, album_ids, admin_client)
    post(admin_client, f"/requests/{rid}/stop", page=f"/requests/{rid}")
    for url, prefix in ((f"/requests/{rid}", ""), (f"/m/requests/{rid}", "/m")):
        html = admin_client.get(url).text
        assert html.count("data-choose") == 3 and "data-stop-download" not in html
        assert html.count("data-slots") == 3 and "queue 0" in html
        assert f'action="{prefix}/requests/{rid}/choose"' in html
        assert 'role="progressbar"' not in html
        assert "data-network-search" in html  # and the search by hand above them
        assert html.index("data-network-search") < html.index("data-candidates")


def test_the_choose_button_is_not_shown_once_the_candidate_is_downloaded(
    admin_client, db, album_ids
):
    rid = downloading(db, album_ids, admin_client)
    svc.set_status(db, rid, "downloaded")
    db.commit()
    html = admin_client.get(f"/requests/{rid}").text
    assert "data-choose" not in html and "data-stop-download" not in html
    assert "Downloaded" in html.split('data-candidate-group="0"', 1)[1]


def test_the_search_by_hand_is_offered_when_nothing_was_found(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    svc.no_results(db, req.id, "aretha franklin lady soul")
    db.commit()
    for url, prefix in ((f"/requests/{req.id}", ""), (f"/m/requests/{req.id}", "/m")):
        html = admin_client.get(url).text
        assert "Search the network by hand" in html and "data-candidates" not in html
        assert f'action="{prefix}/requests/{req.id}/search"' in html


def test_the_phone_can_search_the_network_by_hand(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    svc.no_results(db, req.id, "x")
    db.commit()
    r = post(
        admin_client,
        f"/m/requests/{req.id}/search",
        {"query": "lady soul"},
        page=f"/m/requests/{req.id}",
    )
    assert r.status_code == 303 and r.headers["location"] == f"/m/requests/{req.id}"
    db.expire_all()
    assert requests_in(db)[0].status == "searching"


def test_the_expanded_files_say_what_has_no_counterpart(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    with_candidates(db, req, count=1)
    svc.awaiting_choice(db, req.id)
    known_tracks(db, album_ids[1])
    html = admin_client.get(f"/requests/{req.id}").text
    assert "No matching file" in html and 'data-row="no_file"' in html
    # the page keeps what the user opened while it polls (the state lives outside the swapped part)
    assert "window.dkOpen" in html and "dkIdle()" not in html.split("data-candidates", 1)[0]


# ------------------------------------------------------- the page does not jump on a phone


def test_polling_waits_for_the_scrolling_to_end_and_a_swap_above_keeps_the_view(admin_client):
    html = admin_client.get("/m/artists").text
    assert "dkLastMove" in html and "htmx:beforeSwap" in html and "scrollTo" in html
