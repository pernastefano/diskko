"""Requesting an album, the requests pages, the manual choice, cancel and retry."""

import json

import pytest
import respx
from sqlalchemy import func, select

from app.integrations.base import run_check
from app.integrations.slskd import Slskd
from app.models import (
    DownloadFile,
    DownloadRequest,
    Job,
)
from app.services import downloads as svc
from app.services.candidate_selection import select_candidates
from tests.conftest import post
from tests.dbhelpers import make_artist, make_rg
from tests.fake_slskd import KEY, flac_album
from tests.test_candidate_selection import WANTED, album, resp

HX = {"HX-Request": "true"}


@pytest.fixture
def settings(settings):
    return settings.model_copy(update={"slskd_url": "http://slskd.test:5030", "slskd_api_key": KEY})


@pytest.fixture
def album_ids(db):
    artist = make_artist(db, "Aretha Franklin")
    group = make_rg(db, artist, "Lady Soul", 1968)
    return artist.id, group.id


def request_it(client, ids, **kw):
    artist_id, group_id = ids
    return post(
        client, f"/artist/{artist_id}/request/{group_id}", page=f"/artist/{artist_id}", **kw
    )


def requests_in(db):
    db.expire_all()
    return db.scalars(select(DownloadRequest).order_by(DownloadRequest.id)).all()


def jobs(db, type_):
    db.expire_all()
    return db.scalars(select(Job).where(Job.type == type_).order_by(Job.id)).all()


def with_candidates(db, request, count=3):
    from tests.test_candidate_selection import GOOD

    responses = [resp(f"user{i}", album(GOOD, 10), queue=i * 5) for i in range(count)]
    found = select_candidates(
        responses, WANTED, __import__("app.quality", fromlist=["x"]).DEFAULT_PROFILES, limit=5
    )
    svc.store_candidates(db, request.id, found, "aretha franklin lady soul")
    db.commit()
    return found


# ------------------------------------------------------------------- the button


def test_pressing_the_button_queues_a_search(admin_client, db, album_ids):
    r = request_it(admin_client, album_ids, headers=HX)
    assert r.status_code == 200 and 'data-request-status="queued"' in r.text
    assert (
        "<html" not in r.text and 'hx-trigger="every 3s [dkIdle()]"' in r.text
    )  # it follows the request
    [req] = requests_in(db)
    assert (req.status, req.mode, req.quality_key) == ("queued", "auto", "flac_standard")
    [job] = jobs(db, "slskd_search")
    assert job.queue == "slskd" and json.loads(job.payload_json) == {"request_id": req.id}
    assert job.dedupe_key == f"slskd_search:{req.id}" and job.created_by is not None


def test_pressing_it_twice_makes_one_request(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    again = request_it(admin_client, album_ids, headers=HX)
    assert 'data-request-status="queued"' in again.text
    assert len(requests_in(db)) == 1 and len(jobs(db, "slskd_search")) == 1


def test_the_request_of_one_user_shows_for_everyone(admin_client, user_client, db, album_ids):
    request_it(user_client, album_ids, headers=HX)
    artist_id, _ = album_ids
    assert 'data-request-status="queued"' in admin_client.get(f"/artist/{artist_id}").text
    other = request_it(admin_client, album_ids, headers=HX)  # the album is already requested
    assert 'data-request-status="queued"' in other.text and len(requests_in(db)) == 1


def test_without_javascript_the_button_redirects_with_a_message(admin_client, db, album_ids):
    r = request_it(admin_client, album_ids)
    artist_id, _ = album_ids
    assert (
        r.status_code == 303
        and r.headers["location"] == f"/artist/{artist_id}?flash=request_created"
    )
    assert "Request sent" in admin_client.get(r.headers["location"]).text


def test_the_default_mode_comes_from_the_settings(app, settings, admin_client, db, album_ids):
    app.state.settings = settings.model_copy(update={"slskd_mode": "manual"})
    request_it(admin_client, album_ids, headers=HX)
    assert requests_in(db)[0].mode == "manual"


def test_the_artist_page_shows_the_progress_of_a_download(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    req.status, req.progress = "downloading", 42.0
    db.commit()
    artist_id, _ = album_ids
    text = admin_client.get(f"/artist/{artist_id}").text
    assert 'data-request-status="downloading"' in text and "42%" in text
    assert f'href="/requests/{req.id}"' in text and f'hx-get="/requests/{req.id}/control"' in text


def test_a_failed_request_can_be_tried_again_from_the_card(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    svc.set_status(db, req.id, "no_results")
    db.commit()
    artist_id, _ = album_ids
    assert "data-request-again" in admin_client.get(f"/artist/{artist_id}").text
    again = request_it(admin_client, album_ids, headers=HX)
    assert 'data-request-status="queued"' in again.text and len(requests_in(db)) == 2


def test_the_button_needs_a_login_and_csrf(admin_client, new_client, album_ids):
    artist_id, group_id = album_ids
    url = f"/artist/{artist_id}/request/{group_id}"
    assert admin_client.post(url).status_code == 403
    assert new_client().post(url, data={"csrf_token": "x"}).status_code in (401, 403)


def test_unknown_albums_are_404(admin_client, album_ids):
    artist_id, group_id = album_ids
    assert (
        post(admin_client, f"/artist/{artist_id}/request/9999", page="/dashboard").status_code
        == 404
    )
    assert (
        post(admin_client, f"/artist/9999/request/{group_id}", page="/dashboard").status_code == 404
    )


# ------------------------------------------------------------------- the list


def test_the_list_is_empty_at_first(admin_client):
    text = admin_client.get("/requests").text
    assert "data-empty" in text and "No requests yet" in text


def test_users_see_only_their_requests_and_admins_see_all(admin_client, user_client, db):
    a1 = make_artist(db, "Artist One")
    a2 = make_artist(db, "Artist Two")
    g1, g2 = make_rg(db, a1, "Album One", 2000), make_rg(db, a2, "Album Two", 2001)
    request_it(admin_client, (a1.id, g1.id), headers=HX)
    request_it(user_client, (a2.id, g2.id), headers=HX)
    mine = user_client.get("/requests").text
    assert "Album Two" in mine and "Album One" not in mine and "User</th>" not in mine
    everyone = admin_client.get("/requests").text
    assert "Album One" in everyone and "Album Two" in everyone and "bob" in everyone
    assert (
        'hx-trigger="every 5s [dkIdle()]"' in everyone
    )  # something is running: the list refreshes


def test_the_list_does_not_poll_when_nothing_runs(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    svc.set_status(db, requests_in(db)[0].id, "failed", error="all candidates failed")
    db.commit()
    text = admin_client.get("/requests").text
    assert "every 5s" not in text and "all candidates failed" in text


def test_the_requests_link_is_in_the_menu_for_everyone(admin_client, user_client):
    for c in (admin_client, user_client):
        assert 'href="/requests"' in c.get("/dashboard").text


def test_the_page_follows_the_language(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    post(admin_client, "/lang", {"lang": "it", "next": "/dashboard"})
    text = admin_client.get("/requests").text
    assert "Richieste di download" in text and "In coda" in text


# ------------------------------------------------------------------- one request


def test_a_request_may_only_be_seen_by_its_owner_or_an_admin(
    admin_client, user_client, db, album_ids
):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    assert admin_client.get(f"/requests/{req.id}").status_code == 200
    for path in ("", "/body", "/control"):
        assert user_client.get(f"/requests/{req.id}{path}").status_code == 404
    assert user_client.get("/requests/9999").status_code == 404
    assert post(user_client, f"/requests/{req.id}/cancel", page="/dashboard").status_code == 404


def test_the_detail_shows_candidates_files_and_the_job(admin_client, user_client, db, album_ids):
    request_it(user_client, album_ids, headers=HX)
    [req] = requests_in(db)
    found = with_candidates(db, req)
    svc.choose_candidate(db, req, 0)
    svc.create_files(db, req, found[0])
    svc.set_status(db, req.id, "downloading", progress=30.0)
    db.commit()
    mine, admin = (
        user_client.get(f"/requests/{req.id}").text,
        admin_client.get(f"/requests/{req.id}").text,
    )
    for text in (mine, admin):
        assert 'data-candidate="0"' in text and 'data-candidate="2"' in text
        assert "user0" in text and "FLAC Standard" in text and "10 Tracks" in text
        assert text.count("data-file=") == 10 and 'hx-get="/requests/' in text
        assert "downloading" in text and "30%" in text
    assert "Job log" in admin and "Job log" not in mine  # the job is for administrators


def test_manual_mode_shows_a_button_per_candidate_and_downloads_the_chosen_one(
    admin_client, db, album_ids
):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    with_candidates(db, req)
    svc.awaiting_choice(db, req.id)
    db.commit()
    text = admin_client.get(f"/requests/{req.id}").text
    assert text.count("data-choose") == 3 and "Pick the folder to download" in text
    r = post(admin_client, f"/requests/{req.id}/choose", {"index": "1"}, page=f"/requests/{req.id}")
    assert r.status_code == 303
    db.expire_all()
    req = db.get(DownloadRequest, req.id)
    assert (req.status, req.candidate_index) == ("candidate_found", 1)
    [job] = jobs(db, "download_monitor")
    assert json.loads(job.payload_json) == {"request_id": req.id}
    assert "data-choose" not in admin_client.get(f"/requests/{req.id}").text


def test_choosing_is_refused_when_it_does_not_apply(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    r = post(admin_client, f"/requests/{req.id}/choose", {"index": "0"}, page="/requests")
    assert r.headers["location"].endswith("error=request_not_choosing")
    with_candidates(db, req)
    svc.awaiting_choice(db, req.id)
    db.commit()
    bad = post(admin_client, f"/requests/{req.id}/choose", {"index": "9"}, page="/requests")
    assert bad.headers["location"].endswith("error=request_bad_candidate")
    missing = post(admin_client, f"/requests/{req.id}/choose", {}, page="/requests")
    assert missing.headers["location"].endswith("error=request_bad_candidate")
    assert jobs(db, "download_monitor") == []
    assert "That candidate does not exist" in admin_client.get(bad.headers["location"]).text


def test_cancelling_a_request_stops_its_jobs(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    r = post(admin_client, f"/requests/{req.id}/cancel", page=f"/requests/{req.id}")
    assert r.status_code == 303
    db.expire_all()
    assert db.get(DownloadRequest, req.id).status == "cancelled"
    [job] = jobs(db, "slskd_search")
    assert job.status == "cancelled" or job.cancel_requested
    again = post(admin_client, f"/requests/{req.id}/cancel", page="/requests")
    assert again.headers["location"].endswith("error=request_not_active")
    # the album can be requested again afterwards
    assert 'data-request-status="queued"' in request_it(admin_client, album_ids, headers=HX).text


def test_a_failed_request_is_searched_again_with_another_text(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [old] = requests_in(db)
    svc.set_status(db, old.id, "no_results")
    db.commit()
    text = admin_client.get(f"/requests/{old.id}").text
    # one field only, to search by hand: the album's own name is already in it
    assert text.count('name="query"') == 1 and "data-network-search" in text
    assert "data-retry" not in text and 'value="Aretha Franklin Lady Soul"' in text
    r = post(
        admin_client,
        f"/requests/{old.id}/retry",
        {"query": "  lady   soul flac ", "mode": "manual"},
        page=f"/requests/{old.id}",
    )
    new = requests_in(db)[-1]
    assert (
        r.status_code == 303 and r.headers["location"] == f"/requests/{new.id}" and new.id != old.id
    )
    assert (new.query_override, new.mode, new.status) == ("lady soul flac", "manual", "queued")
    assert new.quality_key == old.quality_key
    assert len(jobs(db, "slskd_search")) == 2


def test_only_a_finished_unsuccessful_request_can_be_retried(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    r = post(admin_client, f"/requests/{req.id}/retry", {}, page="/requests")
    assert r.headers["location"].endswith("error=request_not_retryable")
    assert "data-retry" not in admin_client.get(f"/requests/{req.id}").text
    assert len(requests_in(db)) == 1


def test_retrying_needs_slskd(app, settings, admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    svc.set_status(db, req.id, "failed", error="x")
    db.commit()
    app.state.settings = settings.model_copy(update={"slskd_url": ""})
    r = post(admin_client, f"/requests/{req.id}/retry", {}, page="/requests")
    assert r.headers["location"].endswith("error=request_no_slskd")


def test_the_control_partial_follows_the_request(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    svc.set_status(db, req.id, "downloading", progress=70.0)
    db.commit()
    text = admin_client.get(f"/requests/{req.id}/control").text
    assert "<html" not in text and "70%" in text and 'hx-trigger="every 3s [dkIdle()]"' in text
    svc.set_status(db, req.id, "downloaded", progress=100.0)
    db.commit()
    done = admin_client.get(f"/requests/{req.id}/control").text
    assert 'data-request-status="downloaded"' in done


def test_the_detail_does_not_poll_once_finished(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    assert 'hx-trigger="every 3s [dkIdle()]"' in admin_client.get(f"/requests/{req.id}/body").text
    svc.set_status(db, req.id, "downloaded", progress=100.0)
    db.commit()
    assert "every 3s" not in admin_client.get(f"/requests/{req.id}/body").text


def test_files_are_listed_with_their_state(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    db.add(
        DownloadFile(
            request_id=req.id,
            username="alice",
            filename="a\\b\\01 Song.flac",
            size=1000,
            state="InProgress",
            bytes_transferred=500,
        )
    )
    db.commit()
    text = admin_client.get(f"/requests/{req.id}/body").text
    assert "01 Song.flac" in text and "InProgress" in text and "50%" in text
    assert db.scalar(select(func.count(DownloadFile.id))) == 1


# --------------------------------------------------------------- settings and checks


def test_the_slskd_settings_have_the_new_fields(admin_client):
    text = admin_client.get("/settings/integrations").text
    for name in ("downloads_dir", "slskd_mode", "slskd_search_timeout", "slskd_candidates"):
        assert f'name="{name}"' in text
    assert "The user chooses" in text and "Best candidate automatically" in text


def test_saving_the_slskd_settings_applies_them(app, admin_client):
    r = post(
        admin_client,
        "/settings/integrations/slskd",
        {
            "slskd_url": "http://slskd.test:5030",
            "downloads_dir": "/srv/downloads",
            "slskd_mode": "manual",
            "slskd_search_timeout": "45",
            "slskd_candidates": "8",
        },
        page="/settings/integrations",
    )
    assert r.status_code == 303
    s = app.state.settings
    assert (s.slskd_mode, s.slskd_search_timeout, s.slskd_candidates) == ("manual", 45, 8)
    assert str(s.downloads_dir) == "/srv/downloads"
    bad = post(
        admin_client,
        "/settings/integrations/slskd",
        {"slskd_mode": "robot", "slskd_search_timeout": "2", "slskd_candidates": "99"},
        page="/settings/integrations",
    )
    assert bad.status_code == 400


async def test_the_slskd_check_tells_when_soulseek_is_not_connected(settings):
    s = settings.model_copy(update={"slskd_url": "http://slskd.test:5030", "slskd_api_key": KEY})
    base = "http://slskd.test:5030/api/v0/application"

    def payload(connected):
        return {"version": {"current": "0.26.2.0"}, "server": {"isConnected": connected}}

    with respx.mock() as mock:
        mock.get(base).respond(json=payload(True))
        ok = await run_check(Slskd(s))
    with respx.mock() as mock:
        mock.get(base).respond(json=payload(False))
        offline = await run_check(Slskd(s))
    with respx.mock() as mock:
        mock.get(base).respond(json={"version": "0.20"})  # an older answer without "server"
        old = await run_check(Slskd(s))
    assert (ok.code, ok.detail) == ("ok", "0.26.2.0")
    assert offline.ok is False and offline.code == "soulseek_offline"
    assert old.code == "ok"


def test_the_flac_fixture_helper_matches_the_real_shape():
    r = flac_album("alice", "Band\\Album", 2)
    assert set(r["files"][0]) == {
        "filename",
        "size",
        "extension",
        "code",
        "isLocked",
        "bitDepth",
        "sampleRate",
        "length",
    }


# ------------------------------------------------------- the expected files, a search by hand


def known_tracks(db, group_id, count=11):
    from app.integrations.musicbrainz_client import ReleaseData, TrackData
    from app.services.tracklists import store_tracklist

    tracks = [TrackData(1, n, str(n), f"Track {n}", 200_000, None) for n in range(1, count + 1)]
    store_tracklist(
        db,
        group_id,
        ReleaseData("1" * 8 + "-0000-4000-8000-000000000001", None, None, None, tracks),
    )
    db.commit()


def test_each_folder_is_shown_against_the_tracks_the_album_should_have(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    with_candidates(db, req, count=2)
    svc.awaiting_choice(db, req.id)
    known_tracks(db, album_ids[1])
    text = admin_client.get(f"/requests/{req.id}").text
    assert text.count("data-candidate-match") == 2 and "10 of 11" in text
    assert text.count('data-pair-table="candidate"') == 2
    assert "No matching file" in text and "Track 11" in text  # what the folder lacks


def test_the_files_of_a_folder_show_the_expected_track_name_and_length(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    with_candidates(db, req, count=1)
    svc.awaiting_choice(db, req.id)
    known_tracks(db, album_ids[1])
    text = admin_client.get(f"/requests/{req.id}").text
    table = text.split('data-pair-table="candidate"', 1)[1].split("</ul>", 1)[0]
    head = table.split("<ul", 1)[0]
    for column in ("File", "Expected track"):
        assert column in head, column
    assert table.count("data-expected-track") == 11  # one row per track of the release
    assert "Track 1" in table and "(3:20)" in table  # the name and length the release expects
    assert "FLAC" in table  # the format and size sit under the file name


def test_a_candidate_shows_the_folder_first_and_the_user_small_below(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    with_candidates(db, req, count=1)
    svc.awaiting_choice(db, req.id)
    db.commit()
    row = admin_client.get(f"/requests/{req.id}").text.split('data-candidate="0"', 1)[1]
    row = row.split("data-candidate-files", 1)[0]
    folder = row.index("break-words font-medium")
    assert row.index("user0") > folder  # the folder name comes first, the user below it
    assert 'truncate text-xs text-slate-500" title="user0"' in row


def test_the_requests_table_has_fixed_columns_and_only_the_album_is_cut(
    admin_client, db, album_ids
):
    request_it(admin_client, album_ids, headers=HX)
    html = admin_client.get("/requests").text
    assert "table-fixed" in html and "<colgroup>" in html and "overflow-x-auto" not in html
    assert "truncate" in html.split("data-album-title", 1)[1][:200]


def test_without_known_tracks_the_folders_are_listed_as_before(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    with_candidates(db, req, count=2)
    svc.awaiting_choice(db, req.id)
    db.commit()
    text = admin_client.get(f"/requests/{req.id}").text
    assert "data-candidate-match" not in text and "data-expected-files" not in text
    assert text.count("data-candidate-detail") == 2


def test_a_new_search_is_by_hand_only(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [old] = requests_in(db)
    svc.set_status(db, old.id, "no_results")
    db.commit()
    page = admin_client.get(f"/requests/{old.id}").text
    assert 'name="mode"' not in page and page.count('name="query"') == 1  # no choice of mode
    post(
        admin_client,
        f"/requests/{old.id}/retry",
        {"query": " lady  soul "},
        page=f"/requests/{old.id}",
    )
    new = requests_in(db)[-1]
    assert new.id != old.id and new.mode == "manual" and new.query_override == "lady soul"
    payload = json.loads(jobs(db, "slskd_search")[-1].payload_json)
    assert payload == {"request_id": new.id, "browse": True, "query": "lady soul"}
    # without a text the album's own name is searched
    svc.set_status(db, new.id, "failed", error="x")
    db.commit()
    post(admin_client, f"/requests/{new.id}/retry", {}, page=f"/requests/{new.id}")
    payload = json.loads(jobs(db, "slskd_search")[-1].payload_json)
    assert payload["query"] == "Aretha Franklin Lady Soul" and payload["browse"] is True


def test_a_search_by_hand_reads_the_tracks_of_the_album_when_they_are_not_known(
    app, settings, admin_client, db, album_ids
):
    app.state.settings = settings.model_copy(
        update={"mb_user_agent": "diskko-tests (test@example.com)"}
    )
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    svc.set_status(db, req.id, "no_results")
    db.commit()
    post(
        admin_client,
        f"/requests/{req.id}/search",
        {"query": "lady soul"},
        page=f"/requests/{req.id}",
    )
    [job] = jobs(db, "fetch_tracklist")
    assert json.loads(job.payload_json) == {"release_group_id": album_ids[1]}


def test_a_failed_request_keeps_its_retry_field(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    svc.set_status(db, req.id, "failed", error="x")
    db.commit()
    page = admin_client.get(f"/requests/{req.id}").text
    assert "data-retry" in page and page.count('name="query"') == 1


# ------------------------------------------------------- stop a download and choose another


def downloading(db, album_ids, admin_client):
    """A request that downloads the first of three candidates (its files all on their way)."""
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    found = with_candidates(db, req)
    svc.choose_candidate(db, req, 0)
    svc.create_files(db, req, found[0])
    svc.downloading(db, req.id)
    for i, f in enumerate(
        db.scalars(select(DownloadFile).where(DownloadFile.request_id == req.id))
    ):
        f.transfer_id, f.state = f"t{i}", "InProgress"
    from app.jobs import engine

    engine.enqueue(
        db, "download_monitor", {"request_id": req.id}, dedupe_key=svc.monitor_dedupe_key(req.id)
    )
    db.commit()
    return req.id


def test_a_download_can_be_stopped_to_choose_another_candidate(admin_client, db, album_ids):
    rid = downloading(db, album_ids, admin_client)
    page = admin_client.get(f"/requests/{rid}").text
    assert "data-stop-download" in page and "data-cancel" in page
    before = svc.candidates_of(db.get(DownloadRequest, rid))
    r = post(admin_client, f"/requests/{rid}/stop", page=f"/requests/{rid}")
    assert r.status_code == 303 and r.headers["location"] == f"/requests/{rid}"
    db.expire_all()
    req = db.get(DownloadRequest, rid)
    # back to the choice, with every folder still listed (the stopped one too), no file is kept
    assert req.status == "awaiting_choice" and req.candidate_index == -1 and req.progress == 0
    assert [c.username for c in svc.candidates_of(req)] == [c.username for c in before]
    assert db.scalar(select(func.count()).select_from(DownloadFile)) == 0
    assert req.dest_dir and req.dest_dir != f"diskko/{rid}"  # the next one gets a clean folder
    # the transfers are taken out of SLSKD by a job, not by the page; the monitor is stopped
    [job] = jobs(db, "stop_download")
    payload = json.loads(job.payload_json)
    assert payload["request_id"] == rid and payload["dest_dir"] == f"diskko/{rid}"
    assert sorted(payload["transfers"]) == sorted(
        [before[0].username, f"t{i}"] for i in range(len(before[0].files))
    )
    [monitor] = jobs(db, "download_monitor")
    assert monitor.status == "cancelled" or monitor.cancel_requested
    # the others are there to choose from, and so is the search by hand
    page = admin_client.get(f"/requests/{rid}").text
    assert 'data-candidate="0"' in page and "data-stop-download" not in page
    assert page.count("data-choose") == len(before)  # each one can be downloaded (again)
    assert "data-network-search" in page


def test_only_a_download_that_runs_can_be_stopped(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    r = post(admin_client, f"/requests/{req.id}/stop", page=f"/requests/{req.id}")
    assert r.headers["location"].endswith("error=request_not_downloading")
    assert jobs(db, "stop_download") == []
    assert "data-stop-download" not in admin_client.get(f"/requests/{req.id}").text


def test_another_users_download_cannot_be_stopped(admin_client, user_client, db, album_ids):
    rid = downloading(db, album_ids, admin_client)
    assert post(user_client, f"/requests/{rid}/stop", page="/dashboard").status_code == 404
    assert db.get(DownloadRequest, rid).status == "downloading"


async def test_the_stop_job_takes_the_transfers_out_and_deletes_the_files(
    settings, session_factory, tmp_path
):
    import asyncio

    from app.jobs.worker import JobWorker
    from tests.test_jobs_worker import enqueue, fetch

    downloads = tmp_path / "downloads"
    folder = downloads / "diskko" / "7"
    folder.mkdir(parents=True)
    (folder / "01 - half.flac").write_bytes(b"x" * 10)
    cfg = settings.model_copy(
        update={"downloads_dir": str(downloads), "quarantine_dir": "", "job_poll_interval": 0.02}
    )
    worker = JobWorker(cfg, session_factory)
    await worker.start()
    payload = {"request_id": 7, "transfers": [["alice", "t0"]], "dest_dir": "diskko/7"}
    job_id = enqueue(session_factory, "stop_download", payload)
    worker.notify()
    try:
        with respx.mock(assert_all_called=False) as mock:
            gone = mock.delete(url__regex=r".*/transfers/downloads/alice/t0.*").respond(204)
            for _ in range(500):
                job = await asyncio.to_thread(fetch, session_factory, job_id)
                if job.status in ("succeeded", "failed"):
                    break
                await asyncio.sleep(0.02)
    finally:
        await worker.stop()
    assert job.status == "succeeded", job.error
    assert gone.called
    assert folder.is_dir() and not list(folder.iterdir())  # emptied: the next download starts clean
    assert not (downloads / "diskko" / "quarantine").exists()  # deleted, not set aside


# ------------------------------------------------------- one line for each album


def test_a_retried_album_shows_once_with_its_latest_state(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [old] = requests_in(db)
    svc.set_status(db, old.id, "no_results")
    db.commit()
    post(admin_client, f"/requests/{old.id}/retry", {"query": "lady soul"}, page="/requests")
    new = requests_in(db)[-1]
    assert new.id != old.id
    for path in ("/requests", "/m/requests"):
        page = admin_client.get(path).text
        assert f'data-request="{new.id}"' in page or f'href="/m/requests/{new.id}"' in page
        assert f'data-request="{old.id}"' not in page
        assert f'href="/m/requests/{old.id}"' not in page
    # the filters apply to what is shown: the old failure is not a failure any more
    assert f'data-request="{old.id}"' not in admin_client.get("/requests?status=failed").text
    assert f'data-request="{new.id}"' in admin_client.get("/requests?status=active").text
    assert admin_client.get(f"/requests/{old.id}").status_code == 200  # still reachable


def test_a_completed_album_hides_its_earlier_failure(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [old] = requests_in(db)
    svc.set_status(db, old.id, "failed", error="x")
    db.commit()
    post(admin_client, f"/requests/{old.id}/retry", {}, page="/requests")
    new = requests_in(db)[-1]
    svc.set_status(db, new.id, "completed")
    db.commit()
    page = admin_client.get("/requests").text
    assert page.count("data-request=") == 1 and f'data-request="{new.id}"' in page
    assert f'data-request="{new.id}"' in admin_client.get("/requests?status=finished").text


def test_two_people_asking_for_the_same_album_each_keep_their_line(
    admin_client, user_client, db, album_ids
):
    request_it(admin_client, album_ids, headers=HX)
    [first] = requests_in(db)
    svc.set_status(db, first.id, "failed", error="x")
    db.commit()
    request_it(user_client, album_ids, headers=HX)
    page = admin_client.get("/requests").text
    assert page.count("data-request=") == 2  # an administrator sees both, they are not one's retry


# ------------------------------------------------- what was downloaded goes when the download goes


def test_cancelling_a_download_queues_the_cleanup_of_its_files(admin_client, db, album_ids):
    rid = downloading(db, album_ids, admin_client)
    post(admin_client, f"/requests/{rid}/cancel", page=f"/requests/{rid}")
    db.expire_all()
    assert db.get(DownloadRequest, rid).status == "cancelled"
    [job] = jobs(db, "stop_download")
    payload = json.loads(job.payload_json)
    assert payload["request_id"] == rid and payload["dest_dir"] == f"diskko/{rid}"
    assert len(payload["transfers"]) == 10  # the transfers go from SLSKD too


def test_cancelling_before_any_download_has_nothing_to_clean(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    post(admin_client, f"/requests/{req.id}/cancel", page=f"/requests/{req.id}")
    db.expire_all()
    assert db.get(DownloadRequest, req.id).status == "cancelled"
    assert jobs(db, "stop_download") == []


def test_retrying_a_failed_request_deletes_the_files_it_left(admin_client, db, album_ids):
    request_it(admin_client, album_ids, headers=HX)
    [req] = requests_in(db)
    req.status, req.dest_dir = "failed", f"diskko/{req.id}"
    db.commit()
    post(admin_client, f"/requests/{req.id}/retry", {"query": "x y"}, page=f"/requests/{req.id}")
    [job] = jobs(db, "stop_download")
    payload = json.loads(job.payload_json)
    assert payload["request_id"] == req.id and payload["transfers"] == []


def test_the_download_folder_is_emptied_but_never_the_quarantine(tmp_path, settings):
    from app.services.importer import library_import as lib

    downloads = tmp_path / "downloads"
    folder = downloads / "diskko" / "5"
    (folder / "CD1").mkdir(parents=True)
    (folder / "CD1" / "01.flac").write_bytes(b"x")
    (folder / "02.flac").write_bytes(b"x")
    quarantined = downloads / "diskko" / "quarantine" / "9"
    quarantined.mkdir(parents=True)
    (quarantined / "01.flac").write_bytes(b"x")
    cfg = settings.model_copy(update={"downloads_dir": str(downloads), "quarantine_dir": ""})
    assert lib.delete_request_files(cfg, "diskko/5", 5) == 2
    assert folder.is_dir() and not list(folder.iterdir())
    assert lib.delete_request_files(cfg, "diskko/5", 5) == 0  # nothing left, no error
    assert lib.delete_request_files(cfg, "diskko/quarantine", 5) == 0  # never the quarantine
    assert (quarantined / "01.flac").exists()
    assert lib.delete_request_files(cfg, "../../etc", 5) == 0  # outside the downloads area
    assert lib.delete_request_files(cfg, "diskko/404", 404) == 0  # a folder that is not there
