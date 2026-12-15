"""The administrator's settings pages: library, integrations, jobs, albums and quality."""

import os
from itertools import islice
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app.auth.deps import DB, AdminAuth, require_admin
from app.config import Settings
from app.i18n import has_key
from app.integrations.providers import CAPABILITIES, service_enabled
from app.jobs import engine
from app.jobs.engine import ROUTINE_TYPES
from app.models import ACTIVE_STATUSES, ROLE_USER, ROLES, Job, QualityProfile, User
from app.quality import BIT_DEPTHS, BITRATES_KBPS, COLORS, KINDS, SAMPLE_RATES_HZ
from app.services import audit
from app.services import quality_profiles as profiles_service
from app.services.app_settings import set_setting
from app.services.musicbrainz.categories import CATEGORIES
from app.services.musicbrainz.missing import get_missing_types, set_missing_types
from app.services.quality_profiles import ProfileError, default_key
from app.services.runtime_config import (
    FIELDS,
    QUEUES,
    RETENTION_PREFIX,
    SCHEDULE_PRESETS,
    STORAGE_PREFIX,
    Field,
    FieldError,
    apply_runtime_config,
    fields_of,
    overridden_keys,
    parse_value,
    retention_job_types,
    save_values,
    schedule_id,
)
from app.web.routers.dashboard import SCAN_DEDUPE_KEY
from app.web.routers.jobs import notify_worker
from app.web.templating import is_htmx, render

router = APIRouter(prefix="/settings", dependencies=[Depends(require_admin)])

SECTIONS = ("library", "integrations", "services", "jobs", "albums", "quality", "users")
RECLASSIFY_KEY = "reclassify_quality"
GROUPS = (
    "plex",
    "slskd",
    "musicbrainz",
    "coverart",
    "lastfm",
    "listenbrainz",
    "itunes",
    "deezer",
    "wikipedia",
)
# How the integrations page is laid out: (block, its integrations). The connection tests live
# on the Status page, not here.
BLOCKS = (
    ("download", ("plex", "slskd")),
    ("metadata", ("musicbrainz", "coverart", "lastfm")),
    ("free", ("listenbrainz", "itunes", "deezer", "wikipedia")),
)
CHOICE_LABELS = {
    "library_source": "library.source.",
    "slskd_mode": "slskd.mode.",
    **{key: "provider." for key, _ in CAPABILITIES.values()},
}
FOLDER_LISTING_CAP = 100_000


def switch_key(group: str) -> str | None:
    """The on/off setting of an integration (`<group>_enabled`), if it has one."""
    key = f"{group}_enabled"
    return key if key in FIELDS else None


def _form_keys(group: str) -> list[str]:
    """The fields of an integration's form: everything but its on/off switch, which saves itself."""
    return [f.key for f in fields_of("integrations", group) if f.key != switch_key(group)]


def _display_default(base: Settings, field: Field) -> str:
    value = getattr(base, field.key)
    if field.kind == "secret":
        return ""
    return str(value) if value not in ("", None) else ""


def _default_label(base: Settings, field: Field) -> str | None:
    """i18n key that names the default when its raw value is not meant to be read."""
    value = getattr(base, field.key)
    if field.kind == "bool":
        return "settings.yes" if value else "settings.no"
    if field.kind == "choice":
        return CHOICE_LABELS.get(field.key, "") + str(value)
    if field.kind == "cron" and (preset := schedule_id(str(value))):
        return f"settings.schedule.{preset}"
    return None


def field_view(
    request: Request,
    overridden: set[str],
    field: Field,
    submitted: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """What a template needs to draw one field. Secrets never leave this function."""
    settings: Settings = request.app.state.settings
    base: Settings = request.app.state.base_settings
    current = getattr(settings, field.key)
    view: dict[str, Any] = {
        "key": field.key,
        "kind": field.kind,
        "required": field.required,
        "overridden": field.key in overridden,
        "default": _display_default(base, field),
        "default_label": _default_label(base, field),
        "error": f"settings.error.{errors[field.key]}" if errors and field.key in errors else None,
        "choices": [(c, CHOICE_LABELS.get(field.key, "") + c) for c in field.choices],
        "secret_set": field.kind == "secret" and bool(current),
    }
    if field.kind == "secret":
        view["value"] = ""
    elif submitted is not None and field.key in submitted:
        view["value"] = submitted[field.key]
    elif field.kind == "bool":
        view["value"] = bool(current)
    else:
        view["value"] = str(current)
    if field.kind == "bool" and submitted is not None:
        view["value"] = field.key in submitted
    if field.kind == "providers":
        # a service switched off is not offered: it takes no slot and is not listed
        usable = [c for c in field.choices if service_enabled(settings, c)]
        picked = [p for p in str(current).split(",") if p in usable]
        if submitted is not None and any(f"{field.key}_{i}" in submitted for i in (1, 2, 3)):
            picked = [str(submitted.get(f"{field.key}_{i}", "")) for i in range(1, 4)]
        slots = len(usable)
        picked += [""] * slots
        view["choices"] = [(c, CHOICE_LABELS.get(field.key, "") + c) for c in usable]
        view["slots"] = [(i, picked[i - 1]) for i in range(1, slots + 1)]
        view["first"] = field.first
    if field.kind == "cron":
        view["value"] = " ".join(str(view["value"]).split())
        view["presets"] = [(cron, f"settings.schedule.{i}") for i, cron in SCHEDULE_PRESETS]
        view["custom"] = "" if schedule_id(view["value"]) is not None else view["value"]
    return view


def _fields(
    request: Request,
    db: DB,
    fields: list[Field],
    submitted: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    overridden = overridden_keys(db)
    return {f.key: field_view(request, overridden, f, submitted, errors) for f in fields}


def _retention_rows(
    settings: Settings, submitted: dict[str, Any] | None
) -> list[tuple[str, str, str]]:
    """(job type, days typed or saved, what applies when it is left empty) for every job type."""
    overrides = settings.retention_overrides
    rows = []
    for job_type in retention_job_types():
        if submitted is not None and RETENTION_PREFIX + job_type in submitted:
            value = str(submitted[RETENTION_PREFIX + job_type])
        else:
            value = str(overrides.get(job_type, ""))
        if job_type in ROUTINE_TYPES:
            general = str(settings.job_retention_routine_days)
        else:
            general = (
                f"{settings.job_retention_success_days} / {settings.job_retention_failed_days}"
            )
        rows.append((job_type, value, general))
    return rows


def inspect_folder(path: str) -> tuple[str, int | None]:
    """('ok', top-level entries) or the reason the folder cannot be used. Never lists names."""
    folder = Path(path)
    if not folder.exists():
        return "not_found", None
    if not folder.is_dir():
        return "not_directory", None
    if not os.access(folder, os.R_OK | os.X_OK):
        return "not_readable", None
    try:
        return "ok", sum(1 for _ in islice(os.scandir(folder), FOLDER_LISTING_CAP))
    except OSError:
        return "not_readable", None


# ------------------------------------------------------------------------ pages


def _page(
    request: Request,
    db: DB,
    section: str,
    *,
    status_code: int = 200,
    submitted: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    error_group: str = "",
):
    settings: Settings = request.app.state.settings
    ctx: dict[str, Any] = {
        "section": section,
        "sections": SECTIONS,
        "errors": errors or {},
        "error_group": error_group,
    }
    if section == "library":
        ctx["fields"] = _fields(request, db, fields_of("library"), submitted, errors)
        ctx["active_job"] = db.scalar(
            select(Job.id).where(Job.dedupe_key == SCAN_DEDUPE_KEY, Job.status.in_(ACTIVE_STATUSES))
        )
    elif section == "integrations":
        fields = _fields(request, db, fields_of("integrations"), submitted, errors)
        ctx["fields"] = fields
        ctx["blocks"] = BLOCKS
        ctx["group_fields"] = {g: [k for k in _form_keys(g)] for g in GROUPS}
        ctx["switches"] = {
            g: {"on": bool(getattr(settings, k)), "key": k, "error": None}
            for g in GROUPS
            if (k := switch_key(g))
        }
    elif section == "services":
        ctx["fields"] = _fields(request, db, fields_of("services"), submitted, errors)
        ctx["provider_keys"] = [k for k, _ in CAPABILITIES.values()]
    elif section == "jobs":
        concurrency = settings.queue_concurrency
        shown = {q: str(concurrency.get(q, 1)) for q in QUEUES}
        if submitted:
            shown.update({q: str(submitted.get(f"queue_{q}", shown[q])) for q in QUEUES})
        ctx["queues"] = [(q, shown[q], q == "musicbrainz") for q in QUEUES]
        ctx["retention"] = _retention_rows(settings, submitted)
        ctx["fields"] = _fields(request, db, fields_of("jobs"), submitted, errors)
    elif section == "albums":
        ctx["categories"] = CATEGORIES
        ctx["selected_types"] = get_missing_types(db)
    else:  # pragma: no cover - guarded by the route
        raise HTTPException(status_code=404, detail="not_found")
    return render(request, f"settings/{section}.html", ctx, status_code=status_code)


def render_users_section(
    request: Request,
    db: DB,
    *,
    status_code: int = 200,
    modal: str = "",
    form: dict[str, str] | None = None,
    modal_error: str | None = None,
):
    """The users list; the create and reset dialogs open on their own after a failed attempt."""
    params = request.query_params
    modal = modal or params.get("modal", "")
    reset_user = None
    if modal == "reset":
        uid = params.get("uid", "")
        reset_user = db.get(User, int(uid)) if uid.isdigit() else None
        if reset_user is None:
            modal = ""
    elif modal != "create":
        modal = ""
    error = None
    key = f"error.{params.get('error', '')}"
    if params.get("error") and has_key(key):
        if modal:
            modal_error = modal_error or key  # a failed dialog shows its error inside the dialog
        else:
            error = key
    ctx = {
        "section": "users",
        "sections": SECTIONS,
        "users": db.scalars(select(User).order_by(User.username)).all(),
        "roles": ROLES,
        "modal": modal,
        "reset_user": reset_user,
        "form_username": (form or {}).get("username", ""),
        "form_role": (form or {}).get("role", ROLE_USER),
        "modal_error": modal_error,
        "error": error,
    }
    return render(request, "settings/users.html", ctx, status_code=status_code)


def render_quality_section(
    request: Request,
    db: DB,
    *,
    status_code: int = 200,
    modal: str = "",
    edit_id: int | None = None,
    form: dict[str, str] | None = None,
    modal_error: str | None = None,
):
    """The profile list; the add/edit dialog opens on its own after a failed attempt."""
    params = request.query_params
    rows = list(db.scalars(select(QualityProfile).order_by(QualityProfile.rank.desc())))
    if modal not in ("create", "edit"):
        modal = ""
    editing = next((r for r in rows if r.id == edit_id), None)
    if modal == "edit" and editing is None:
        modal = ""
    error = None
    key = f"error.{params.get('error', '')}"
    if params.get("error") and has_key(key):
        error = key
    values = form or {}
    if editing is not None and not form:
        values = {
            "name": editing.name,
            "kind": editing.kind,
            "color": editing.color,
            "min_bit_depth": str(editing.min_bit_depth or ""),
            "min_sample_rate": f"{(editing.min_sample_rate or 0) / 1000:g}"
            if editing.min_sample_rate
            else "",
            "min_bitrate": str(editing.min_bitrate or ""),
            "accept_v0": "1" if editing.accept_v0 else "",
        }
    ctx = {
        "section": "quality",
        "sections": SECTIONS,
        "profiles": rows,
        "default_key": default_key(db),
        "kinds": KINDS,
        "colors": COLORS,
        "bit_depths": [str(b) for b in BIT_DEPTHS],
        "sample_rates": [f"{hz / 1000:g}" for hz in SAMPLE_RATES_HZ],  # kHz, as shown and posted
        "bitrates": [str(b) for b in BITRATES_KBPS],
        "modal": modal,
        "editing": editing,
        "form": values,
        "modal_error": modal_error,
        "error": error,
        "active_job": db.scalar(
            select(Job.id).where(Job.dedupe_key == RECLASSIFY_KEY, Job.status.in_(ACTIVE_STATUSES))
        ),
    }
    return render(request, "settings/quality.html", ctx, status_code=status_code)


@router.get("")
def settings_index():
    return RedirectResponse("/settings/library", status_code=303)


@router.get("/{section}")
def settings_page(request: Request, db: DB, section: str):
    if section not in SECTIONS:
        raise HTTPException(status_code=404, detail="not_found")
    if section == "users":
        return render_users_section(request, db)
    if section == "quality":
        return render_quality_section(request, db)
    return _page(request, db, section)


# ----------------------------------------------------------------------- saving


def _plex_switch_error(settings: Settings, on: bool) -> str | None:
    """Plex cannot be switched off while it is the library."""
    return "plex_is_library" if not on and settings.library_source == "plex" else None


def _plex_in_use(settings: Settings, fields: list[Field], form) -> dict[str, str]:
    """Plex cannot be chosen as the library while it is off."""
    keys = {f.key for f in fields}
    if (
        "library_source" in keys
        and form.get("library_source") == "plex"
        and not settings.plex_enabled
    ):
        return {"library_source": "plex_is_off"}
    return {}


async def _save(
    request: Request,
    db: DB,
    section: str,
    fields: list[Field],
    *,
    error_group: str = "",
    actor: User | None = None,
):
    form = await request.form()
    reset = set(form.getlist("reset")) & {f.key for f in fields}
    errors = save_values(db, fields, form, reset=reset)
    if not errors:
        errors = _plex_in_use(request.app.state.settings, fields, form)
    if errors:
        db.rollback()
        submitted = {k: v for k, v in form.items() if isinstance(v, str)}
        return _page(
            request,
            db,
            section,
            status_code=400,
            submitted=submitted,
            errors=errors,
            error_group=error_group,
        )
    audit.record(
        db,
        actor,
        "settings.saved",
        target_type="settings",
        label=section,
        details={"section": section, "fields": sorted(f.key for f in fields if f.key in form)},
    )
    db.commit()
    apply_runtime_config(request.app)
    return RedirectResponse(f"/settings/{section}?flash=settings_saved", status_code=303)


@router.post("/library/check")
async def check_library_folder(request: Request):
    """Does the folder exist and can the app read it? (a quick look, never a scan)"""
    form = await request.form()
    raw = str(form.get("music_dir", ""))
    try:
        path = parse_value(FIELDS["music_dir"], raw)
    except FieldError as exc:
        return render(request, "settings/_path_check.html", {"state": "invalid", "code": exc.code})
    state, entries = inspect_folder(path)
    return render(request, "settings/_path_check.html", {"state": state, "entries": entries})


@router.post("/library/scan")
async def scan_library(request: Request, db: DB, auth: AdminAuth):
    """Queue a library scan ("force" in the form makes it a full rescan)."""
    form = await request.form()
    job = engine.enqueue(
        db,
        "scan_library",
        {"force": form.get("force") == "1"},
        dedupe_key=SCAN_DEDUPE_KEY,
        created_by=auth.user.id,
    )
    audit.record(
        db, auth.user, "library.scan", details={"full": form.get("force") == "1", "job": job.id}
    )
    db.commit()
    notify_worker(request)
    return RedirectResponse(f"/admin/jobs/{job.id}", status_code=303)


@router.post("/library")
async def save_library(request: Request, db: DB, auth: AdminAuth):
    return await _save(request, db, "library", fields_of("library"), actor=auth.user)


@router.post("/integrations/{group}")
async def save_integration(request: Request, db: DB, auth: AdminAuth, group: str):
    if group not in GROUPS:
        raise HTTPException(status_code=404, detail="not_found")
    return await _save(
        request,
        db,
        "integrations",
        [FIELDS[k] for k in _form_keys(group)],
        error_group=group,
        actor=auth.user,
    )


def _restore_in_lists(db, settings: Settings, group: str) -> None:
    """A service switched on again is put back at the end of the lists it was dropped from (the
    Services page does not offer a service that is off, so saving it leaves it out)."""
    name = {"coverart": "coverartarchive"}.get(group, group)
    for key, known in CAPABILITIES.values():
        listed = [p for p in str(getattr(settings, key, "")).split(",") if p]
        if name in known and name not in listed:
            set_setting(db, STORAGE_PREFIX + key, ",".join([*listed, name]))


@router.post("/integrations/{group}/switch")
async def switch_integration(
    request: Request,
    db: DB,
    auth: AdminAuth,
    group: str,
    enabled: Annotated[str, Form()] = "",
):
    """Switch a service on or off: saved at once, no Save button. Answers with the switch alone
    (for HTMX) or goes back to the page."""
    key = switch_key(group) if group in GROUPS else None
    if key is None:
        raise HTTPException(status_code=404, detail="not_found")
    settings: Settings = request.app.state.settings
    on = enabled.strip().lower() in ("1", "true", "on", "yes")
    code = _plex_switch_error(settings, on) if group == "plex" else None
    if code is None:
        set_setting(db, STORAGE_PREFIX + key, on)
        if on:
            _restore_in_lists(db, settings, group)
        audit.record(
            db,
            auth.user,
            "settings.saved",
            target_type="settings",
            label="integrations",
            details={"section": "integrations", "fields": [key]},
        )
        db.commit()
        settings = apply_runtime_config(request.app)
    if is_htmx(request):
        view = {
            "on": bool(getattr(settings, key)),
            "key": key,
            "error": f"settings.error.{code}" if code else None,
        }
        return render(request, "settings/_switch.html", {"group": group, "sw": view})
    target = (
        f"/settings/integrations?error={code}"
        if code
        else "/settings/integrations?flash=settings_saved"
    )
    return RedirectResponse(target, status_code=303)


@router.post("/services")
async def save_services(request: Request, db: DB, auth: AdminAuth):
    return await _save(request, db, "services", fields_of("services"), actor=auth.user)


@router.post("/jobs")
async def save_jobs(request: Request, db: DB, auth: AdminAuth):
    return await _save(request, db, "jobs", fields_of("jobs"), actor=auth.user)


@router.post("/albums/types")
async def save_missing_types(request: Request, db: DB, auth: AdminAuth):
    form = await request.form()
    set_missing_types(db, form.getlist("types"))
    audit.record(
        db,
        auth.user,
        "settings.saved",
        target_type="settings",
        label="albums",
        details={"section": "albums", "types": sorted(form.getlist("types"))},
    )
    db.commit()
    return RedirectResponse("/settings/albums?flash=settings_saved", status_code=303)


# ---------------------------------------------------------------------- quality


def _profiles_changed(request: Request, db: DB, auth: AdminAuth, *, recompute: bool = True):
    """Save, refresh what the app keeps in memory and start the re-evaluation of the library."""
    audit.record(db, auth.user, "quality.changed", target_type="settings", label="quality")
    db.commit()
    apply_runtime_config(request.app)
    if recompute:
        engine.enqueue(db, RECLASSIFY_KEY, {}, dedupe_key=RECLASSIFY_KEY, created_by=auth.user.id)
        notify_worker(request)
    return RedirectResponse("/settings/quality?flash=quality_saved", status_code=303)


def _quality_error(code: str) -> RedirectResponse:
    return RedirectResponse(f"/settings/quality?error={code}", status_code=303)


async def _profile_form(request: Request) -> dict[str, str]:
    form = await request.form()
    return {k: v for k, v in form.items() if isinstance(v, str)}


@router.post("/quality/profiles")
async def create_quality_profile(request: Request, db: DB, auth: AdminAuth):
    form = await _profile_form(request)
    try:
        profiles_service.create_profile(db, profiles_service.parse_form(form))
    except ProfileError as exc:
        db.rollback()
        return render_quality_section(
            request, db, status_code=400, modal="create", form=form, modal_error=f"error.{exc.code}"
        )
    return _profiles_changed(request, db, auth)


@router.post("/quality/profiles/{profile_id}")
async def update_quality_profile(request: Request, db: DB, auth: AdminAuth, profile_id: int):
    form = await _profile_form(request)
    try:
        profiles_service.update_profile(db, profile_id, profiles_service.parse_form(form))
    except ProfileError as exc:
        db.rollback()
        if exc.code == "quality_not_found":
            return _quality_error(exc.code)
        return render_quality_section(
            request,
            db,
            status_code=400,
            modal="edit",
            edit_id=profile_id,
            form=form,
            modal_error=f"error.{exc.code}",
        )
    return _profiles_changed(request, db, auth)


@router.post("/quality/profiles/{profile_id}/move")
async def move_quality_profile(request: Request, db: DB, auth: AdminAuth, profile_id: int):
    form = await _profile_form(request)
    direction = form.get("direction", "")
    if direction not in ("up", "down"):
        raise HTTPException(status_code=404, detail="not_found")
    try:
        profiles_service.move_profile(db, profile_id, direction)
    except ProfileError as exc:
        db.rollback()
        return _quality_error(exc.code)
    return _profiles_changed(request, db, auth)


@router.post("/quality/profiles/{profile_id}/delete")
async def delete_quality_profile(request: Request, db: DB, auth: AdminAuth, profile_id: int):
    try:
        profiles_service.delete_profile(db, profile_id)
    except ProfileError as exc:
        db.rollback()
        return _quality_error(exc.code)
    return _profiles_changed(request, db, auth)


@router.post("/quality/default")
async def set_default_quality(request: Request, db: DB, auth: AdminAuth):
    form = await _profile_form(request)
    try:
        profiles_service.set_default(db, form.get("key", ""))
    except ProfileError as exc:
        db.rollback()
        return _quality_error(exc.code)
    return _profiles_changed(request, db, auth, recompute=False)


@router.post("/quality/restore")
async def restore_quality_profiles(request: Request, db: DB, auth: AdminAuth):
    profiles_service.restore_defaults(db)
    return _profiles_changed(request, db, auth)
