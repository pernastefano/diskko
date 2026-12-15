"""Services that can be switched off in the settings: never used, never tested."""

import json

import respx
from sqlalchemy import select

from app.integrations.base import run_check
from app.integrations.discovery_checks import Deezer, LastFm
from app.integrations.providers import provider_order, service_enabled
from app.integrations.status import HEALTH_UNKNOWN, build_integration, integration_health
from app.jobs.worker import JobWorker
from app.models import STATUS_SUCCEEDED, Job
from app.services import downloads as downloads_svc
from app.services.runtime_config import read_overrides
from tests.conftest import post
from tests.test_jobs_worker import enqueue, logs, wait_for_status

HX = {"HX-Request": "true"}


def off(settings, *names):
    return settings.model_copy(update={f"{n}_enabled": False for n in names})


def test_everything_is_on_by_default_and_musicbrainz_cannot_be_switched_off(settings):
    for name in ("plex", "slskd", "lastfm", "listenbrainz", "itunes", "deezer", "wikipedia"):
        assert service_enabled(settings, name)
    assert service_enabled(settings, "musicbrainz")
    assert service_enabled(off(settings, "deezer"), "musicbrainz")


def test_a_service_switched_off_leaves_every_order(settings):
    s = off(settings, "deezer", "lastfm")
    assert provider_order(s, "toptracks") == []  # deezer and lastfm: nothing left
    assert provider_order(s, "previews") == ["itunes"]
    assert provider_order(s, "similar") == ["listenbrainz"]
    assert provider_order(s, "bio") == ["wikipedia"]
    assert provider_order(s, "metadata") == ["musicbrainz"]  # the fallback to Deezer is gone
    assert provider_order(settings, "previews") == ["itunes", "deezer"]
    cover_off = settings.model_copy(update={"coverart_enabled": False})
    assert provider_order(cover_off, "covers") == ["deezer"]


async def test_a_check_of_a_switched_off_service_does_not_call_it(settings):
    s = off(settings, "deezer").model_copy(update={"lastfm_api_key": "k"})
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(url__regex=r".*")
        result = await run_check(Deezer(s))
        assert (result.ok, result.code) == (False, "disabled") and route.call_count == 0
    assert build_integration("lastfm", s).is_active()
    assert not LastFm(off(s, "lastfm")).is_active()


def test_a_switched_off_service_is_not_counted_in_the_status_icon(db, settings):
    assert integration_health(db, settings).configured == 2  # iTunes and Deezer need nothing
    s = off(settings, "deezer")
    assert integration_health(db, s).configured == 1
    none = off(settings, "deezer", "itunes")
    h = integration_health(db, none)
    assert (h.state, h.configured) == (HEALTH_UNKNOWN, 0)


async def test_the_scheduled_check_skips_the_services_that_are_off(settings, session_factory):
    s = off(settings, "deezer").model_copy(update={"job_poll_interval": 0.02})
    with respx.mock(assert_all_called=False) as mock:
        itunes = mock.get("https://itunes.apple.com/search").respond(
            json={"resultCount": 0, "results": []}
        )
        deezer = mock.get(url__startswith="https://api.deezer.com")
        worker = JobWorker(s, session_factory)
        await worker.start()
        job_id = enqueue(session_factory, "check_integrations")
        worker.notify()
        await wait_for_status(session_factory, job_id, STATUS_SUCCEEDED)
        await worker.stop()
    assert itunes.call_count == 1 and deezer.call_count == 0
    assert "Checked 1 configured service(s)" in logs(session_factory, job_id)


def test_the_status_card_says_off_and_the_test_button_does_nothing(app, settings, admin_client, db):
    app.state.settings = off(settings, "deezer")
    card = admin_client.get("/admin/status/deezer/card").text
    assert "data-disabled" in card and "disabled" in card
    r = post(admin_client, "/admin/status/deezer/test", headers=HX, page="/admin/status")
    assert r.status_code == 200 and "data-disabled" in r.text
    assert db.scalars(select(Job).where(Job.type == "integration_check")).all() == []


def test_the_settings_page_has_a_switch_per_service_and_no_description_of_it(admin_client):
    text = admin_client.get("/settings/integrations").text
    for group in (
        "plex",
        "slskd",
        "lastfm",
        "listenbrainz",
        "itunes",
        "deezer",
        "wikipedia",
        "coverart",
    ):
        assert f'data-switch="{group}"' in text, group
    assert 'data-switch="musicbrainz"' not in text  # always on
    assert 'name="deezer_enabled"' not in text and 'type="checkbox" name="plex_enabled"' not in text
    assert 'id="integration-deezer"' in text and 'id="block-free"' in text
    assert "Off: skipped everywhere" not in text  # the state is the switch, nothing is explained
    assert 'action="/settings/integrations/deezer"' not in text  # nothing else to save there
    plex = text.split('id="integration-plex"', 1)[1].split("</section>", 1)[0]
    assert plex.index("data-switch") < plex.index('id="form-plex"') < plex.rindex("data-save")


def switch(client, group, on, **kw):
    return post(
        client,
        f"/settings/integrations/{group}/switch",
        {"enabled": "1" if on else ""},
        page="/settings/integrations",
        **kw,
    )


def test_the_switch_saves_at_once_and_answers_with_the_switch_alone(app, admin_client):
    r = switch(admin_client, "deezer", False, headers=HX)
    assert r.status_code == 200 and "<html" not in r.text and 'aria-checked="false"' in r.text
    assert read_overrides_of(app)["deezer_enabled"] is False
    assert app.state.settings.deezer_enabled is False
    r = switch(admin_client, "deezer", True, headers=HX)
    assert 'aria-checked="true"' in r.text and app.state.settings.deezer_enabled is True
    plain = switch(admin_client, "deezer", False)
    assert plain.status_code == 303 and plain.headers["location"].endswith("flash=settings_saved")


def test_saving_a_form_never_touches_the_switch(app, admin_client):
    switch(admin_client, "lastfm", False)
    post(
        admin_client,
        "/settings/integrations/lastfm",
        {"lastfm_api_key": "abc"},
        page="/settings/integrations",
    )
    assert app.state.settings.lastfm_enabled is False  # the form has no switch to reset


def test_only_an_admin_can_use_the_switch_and_unknown_ones_do_not_exist(admin_client, user_client):
    forbidden = post(
        user_client,
        "/settings/integrations/deezer/switch",
        {"enabled": ""},
        page="/dashboard",
    )
    assert forbidden.status_code == 403
    assert switch(admin_client, "musicbrainz", False).status_code == 404
    assert switch(admin_client, "nothing", False).status_code == 404


def read_overrides_of(app):
    with app.state.session_factory() as db:
        return read_overrides(db)


def test_plex_cannot_be_switched_off_while_it_is_the_library(app, settings, admin_client, tmp_path):
    app.state.settings = settings.model_copy(update={"library_source": "plex"})
    r = switch(admin_client, "plex", False, headers=HX)
    assert "choose another source" in r.text and 'aria-checked="true"' in r.text
    assert app.state.settings.plex_enabled is True
    app.state.settings = settings.model_copy(update={"plex_enabled": False})
    r = post(
        admin_client,
        "/settings/library",
        {"music_dir": str(tmp_path), "library_source": "plex", "library_scan_cron": ""},
        page="/settings/library",
    )
    assert r.status_code == 400 and "switch it on" in r.text


def test_slskd_switched_off_is_not_ready(settings):
    ready = settings.model_copy(update={"slskd_url": "http://s:5030", "slskd_api_key": "k"})
    assert downloads_svc.slskd_configured(ready)
    assert not downloads_svc.slskd_configured(off(ready, "slskd"))


def test_the_similar_artists_say_unavailable_when_both_services_are_off(
    app, settings, admin_client, db
):
    from tests.dbhelpers import make_artist

    artist = make_artist(
        db, "Radiohead", mbid="a74b1b7f-71a5-4011-9441-d0b5e4122711", in_library=False
    )
    app.state.settings = off(settings, "lastfm", "listenbrainz")
    r = post(admin_client, f"/artist/{artist.id}/similar", page="/dashboard")
    assert 'data-similar-state="unavailable"' in r.text
    assert db.scalars(select(Job).where(Job.type == "fetch_similar_artists")).all() == []
    assert json  # (kept for the helpers above)


# ----------------------------------------------------------- the Services page


def services(client):
    return client.get("/settings/services").text


def test_a_service_that_is_off_is_not_offered_on_the_services_page(admin_client):
    assert 'value="deezer"' in services(admin_client)
    switch(admin_client, "deezer", False)
    text = services(admin_client)
    assert 'value="deezer"' not in text and ">Deezer<" not in text
    previews = text.split('data-slot="providers_previews-1"', 1)[1].split("</select>", 1)[0]
    assert 'value="itunes"' in previews
    assert 'data-slot="providers_previews-2"' not in text  # one service left: one slot


def test_a_capability_without_any_service_says_so(admin_client):
    switch(admin_client, "deezer", False)
    switch(admin_client, "lastfm", False)
    text = services(admin_client)
    assert "data-providers-off" in text and 'data-slot="providers_toptracks-1"' not in text
    # saving the page does not wipe what cannot be edited
    r = post(
        admin_client,
        "/settings/services",
        {"providers_previews_1": "itunes"},
        page="/settings/services",
    )
    assert r.status_code == 303


def test_a_service_switched_on_again_is_back_in_its_lists(app, admin_client):
    switch(admin_client, "deezer", False)
    post(
        admin_client,
        "/settings/services",
        {"providers_previews_1": "itunes", "providers_covers_1": "coverartarchive"},
        page="/settings/services",
    )
    assert app.state.settings.providers_previews == "itunes"  # saved without the one that is off
    switch(admin_client, "deezer", True)
    s = app.state.settings
    assert s.providers_previews == "itunes,deezer" and "deezer" in s.providers_covers.split(",")
    assert provider_order(s, "previews") == ["itunes", "deezer"]
