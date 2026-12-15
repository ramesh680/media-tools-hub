from __future__ import annotations

from copy import deepcopy
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs
import json
import os
import uuid

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.services.cache import TTLCache
from app.services.billboard import BillboardArtist100Service
from app.services.box_office_mojo import BoxOfficeMojoService
from app.services.exporting import ExportService
from app.services.excel_validator import ExcelValidatorService
from app.services.history import HistoryRepository
from app.services.http_client import HttpClient
from app.services.imdb import IMDbEnrichmentService
from app.services.imdb_verifier import IMDbBulkVerifierService
from app.services.jobs import JobManager, release_memory
from app.services.metacritic import MetacriticParser, metacritic_url_for_row
from app.services.validator_history import ValidatorHistoryRepository
from app.services.validator_jobs import ValidatorJobManager
from app.services.movie_trailer_feed import MovieTrailerFeedService
from app.services.youtube_release_verifier import YouTubeReleaseVerifierService
from app.services.indian_release_tracker import (
    IMDB_RULE_TITLE_TYPES, IMDB_SEARCH_URL_TEMPLATE, INDIAN_LANGUAGES, LANGUAGE_STATES, MAJOR_LANGUAGES,
    REGIONAL_LANGUAGES, SOURCE_OPTIONS, IndianReleaseTrackerService, apply_release_type, resolve_window, window_for_year)


settings = get_settings()
history_repository = HistoryRepository(settings.database_path)
validator_history_repository = ValidatorHistoryRepository(settings.database_path)
http_client = HttpClient(settings.user_agent, settings.request_timeout_seconds)
metacritic_parser = MetacriticParser(http_client)
imdb_service = IMDbEnrichmentService(
    settings.imdb_cache_dir,
    settings.imdb_dataset_max_age_days,
    http_client,
    settings.tmdb_api_key,
    settings.tmdb_read_access_token,
    settings.omdb_api_key,
)
imdb_verifier_service = IMDbBulkVerifierService(imdb_service)
box_office_service = BoxOfficeMojoService(http_client)
billboard_service = BillboardArtist100Service(http_client, imdb_service)
youtube_release_verifier_service = YouTubeReleaseVerifierService(http_client, settings.youtube_api_key)
# Web version of the indian-regional-release-tracker skill (Wikipedia, IMDb calendar, Wikidata,
# YouTube top-3 channels, CBFC website). See app/services/indian_release_tracker.py.
indian_release_tracker_service = IndianReleaseTrackerService(
    http_client, settings.youtube_api_key, settings.tmdb_api_key,
    settings.tmdb_read_access_token, settings.omdb_api_key, imdb_service)
# Straight scrape of the newest MovieInsider trailer listing pages (first two by
# default) exported as Excel/CSV. No YouTube API, no channel validation.
movie_trailer_feed_service = MovieTrailerFeedService(http_client)
excel_validator_service = ExcelValidatorService(
    http_client,
    metacritic_parser,
    imdb_service,
    settings.tmdb_api_key,
    settings.tmdb_read_access_token,
    settings.youtube_api_key,
)
export_service = ExportService(settings.export_ttl_seconds, settings.google_service_account_json,
                               max_entries=settings.export_cache_max,
                               run_loader=lambda run_id: _load_run_for_export(run_id))
job_manager = JobManager(settings.job_ttl_seconds, history_repository)
validator_job_manager = ValidatorJobManager(settings.job_ttl_seconds)
validator_artifacts = TTLCache(settings.export_ttl_seconds)

app = FastAPI(title=settings.app_name)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")

# Billboard Artist 100 "new entries" (LW = dash) section -> /billboard-new-entries
from app.billboard_new_entries import router as billboard_new_entries_router  # noqa: E402

app.include_router(billboard_new_entries_router)

RELEASE_SCHEDULE_CHANGE_HISTORY_LOOKBACK_DAYS = 14
RELEASE_SCHEDULE_CHANGE_PAST_DAYS = 7
RELEASE_SCHEDULE_CHANGE_FUTURE_DAYS = 30


@app.on_event("startup")
def startup() -> None:
    history_repository.initialize()
    validator_history_repository.initialize()


@app.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "recent_runs": history_repository.list_recent(),
            "today_iso": date.today().isoformat(),
            "upcoming_movies_url": os.getenv("UPCOMING_MOVIES_URL", ""),
            "imdb_enabled": os.getenv("IMDB_ENABLED", "true").strip().lower()
            not in {"0", "false", "no", "off"},
            "tmdb_enabled": imdb_service.tmdb_enabled,
        },
    )


@app.get("/excel-validator", response_class=HTMLResponse)
def excel_validator(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "excel_validator.html",
        {
            "result": None,
            "error_message": "",
            "tmdb_enabled": bool(settings.tmdb_api_key or settings.tmdb_read_access_token),
            "youtube_api_enabled": bool(settings.youtube_api_key),
            "recent_validator_runs": validator_history_repository.list_recent(),
            "default_rules_json": _default_validator_rules_json(),
        },
    )


@app.get("/imdb-verifier", response_class=HTMLResponse)
def imdb_verifier(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "imdb_verifier.html",
        {
            "recent_runs": history_repository.list_recent(),
        },
    )


@app.get("/youtube-release-verifier", response_class=HTMLResponse)
def youtube_release_verifier(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "youtube_release_verifier.html",
        {
            "recent_runs": history_repository.list_recent(),
            "youtube_api_enabled": bool(settings.youtube_api_key),
        },
    )


@app.get("/indian-release-tracker", response_class=HTMLResponse)
def indian_release_tracker(request: Request) -> HTMLResponse:
    today = date.today()
    return templates.TemplateResponse(
        request,
        "indian_release_tracker.html",
        {
            "recent_runs": history_repository.list_recent(),
            "youtube_api_enabled": bool(settings.youtube_api_key),
            "languages": INDIAN_LANGUAGES,
            "major_languages": MAJOR_LANGUAGES,
            "regional_languages": REGIONAL_LANGUAGES,
            "language_states": LANGUAGE_STATES,
            "source_options": SOURCE_OPTIONS,
            "imdb_title_types": IMDB_RULE_TITLE_TYPES,
            "imdb_rule_template": IMDB_SEARCH_URL_TEMPLATE.replace("{TITLE_TYPES}", IMDB_RULE_TITLE_TYPES),
            "today_iso": today.isoformat(),
            "release_years": list(range(2024, today.year + 3)),
            "next_year_iso": today.replace(year=today.year + 1).isoformat() if not (today.month == 2 and today.day == 29)
            else (today + timedelta(days=365)).isoformat(),
        },
    )


@app.get("/indian-release-tracker/diagnostics")
def indian_release_tracker_diagnostics() -> dict:
    """Self-test: which sources can THIS deployment reach (IMDb, TMDB, OMDb, YouTube, ...)."""
    svc = IndianReleaseTrackerService(
        http_client, settings.youtube_api_key, settings.tmdb_api_key,
        settings.tmdb_read_access_token, settings.omdb_api_key, imdb_service)
    checks = svc.diagnose()
    return {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "ok": sum(c["status"] == "OK" for c in checks), "total": len(checks), "checks": checks}


@app.post("/indian-release-tracker/start", response_class=HTMLResponse)
async def start_indian_release_tracker(request: Request, bulk_file: UploadFile | None = File(None)) -> HTMLResponse:
    form = await request.form()
    languages = [str(v) for v in form.getlist("languages") if str(v) != "all"]
    filename = bulk_file.filename if bulk_file and bulk_file.filename else ""
    file_content = await bulk_file.read() if bulk_file and bulk_file.filename else None
    bulk_text = str(form.get("bulk_text") or "")
    title_name = str(form.get("title_name") or "").strip()
    imdb_code = str(form.get("imdb_code") or "").strip()
    if imdb_code and not re.search(r"tt\d{5,}", imdb_code):
        return _error_response(request, "Check the IMDb code", "IMDb tt codes look like tt1234567 (or paste the IMDb title URL).")
    release_type = str(form.get("release_type") or "both")
    custom_start = str(form.get("custom_start") or "")
    custom_end = str(form.get("custom_end") or "")
    if "release_year" in form:                 # dropdown form: Release Year drives the window
        mode, year_start, year_end = window_for_year(str(form.get("release_year") or "all"), date.today())
        custom_start, custom_end = (year_start, year_end) if year_start else (custom_start, custom_end)
        if (file_content or bulk_text.strip()) and not (title_name or imdb_code):
            mode = "4"                         # an uploaded / pasted list = only those titles
    else:                                      # older form: explicit run mode 1-5
        mode = str(form.get("mode") or "2")
    if mode == "4" and not file_content and not bulk_text.strip():
        return _error_response(request, "Title list needed",
                               "Upload a CSV/Excel list or paste titles (Advanced options), or type a Title name, then run again.")
    if mode != "4" and not (title_name or imdb_code):
        s, e, k = resolve_window(mode, date.today(), custom_start, custom_end)
        if apply_release_type(s, e, k, release_type, date.today())[0] is None:
            return _error_response(request, "Nothing to search",
                                   "That release year has no titles of this release type (e.g. pre-release in a past "
                                   "year). Pick another year or set Release Type to Both.")
    job = job_manager.start(
        "indian_release_tracker",
        lambda progress: IndianReleaseTrackerService(
            http_client, settings.youtube_api_key, settings.tmdb_api_key,
            settings.tmdb_read_access_token, settings.omdb_api_key, imdb_service).run(
            mode=mode,
            custom_start=custom_start,
            custom_end=custom_end,
            languages=languages,
            include_tv=form.get("include_tv") == "on",
            youtube_scope=str(form.get("youtube_scope") or "recent"),
            check_cbfc=form.get("check_cbfc") == "on",
            file_content=file_content,
            filename=filename,
            bulk_text=bulk_text,
            api_key_override=str(form.get("youtube_api_key") or ""),
            notes=str(form.get("notes") or ""),
            progress=progress,
            release_type=release_type,
            title_query=title_name,
            music_scope=str(form.get("music_scope") or "include"),
            imdb_query=imdb_code,
            distributor=str(form.get("distributor") or ""),
            cast=str(form.get("cast") or ""),
            producer=str(form.get("producer") or ""),
            channel_query=str(form.get("youtube_channel") or ""),
            sources=[str(v) for v in form.getlist("sources") if str(v) != "all"],
        ),
        heavy=True,
    )
    return _progress_response(request, job.to_dict())


@app.post("/indian-release-tracker/validate", response_class=HTMLResponse)
async def validate_indian_release_titles(request: Request, validate_file: UploadFile | None = File(None)) -> HTMLResponse:
    """Upload an Excel/CSV of titles -> IMDb TT code, distributor, cast, producer, release year and the official
    trailer + music YouTube channels with subscribers and total views (titles released > 30 days ago are skipped)."""
    form = await request.form()
    filename = validate_file.filename if validate_file and validate_file.filename else ""
    file_content = await validate_file.read() if validate_file and validate_file.filename else None
    bulk_text = str(form.get("validate_text") or "")
    if not file_content and not bulk_text.strip():
        return _error_response(request, "Title list needed",
                               "Upload an Excel (.xlsx) or CSV file with a Title column, or paste titles, then validate again.")
    job = job_manager.start(
        "indian_release_validation",
        lambda progress: IndianReleaseTrackerService(
            http_client, settings.youtube_api_key, settings.tmdb_api_key,
            settings.tmdb_read_access_token, settings.omdb_api_key, imdb_service).validate_titles(
            file_content=file_content, filename=filename, bulk_text=bulk_text,
            api_key_override=str(form.get("youtube_api_key") or ""), progress=progress),
        heavy=True,
    )
    return _progress_response(request, job.to_dict())


@app.post("/imdb-verifier/start", response_class=HTMLResponse)
async def start_imdb_verifier(
    request: Request,
    bulk_text: str = Form(""),
    bulk_file: UploadFile | None = File(None),
) -> HTMLResponse:
    filename = bulk_file.filename if bulk_file and bulk_file.filename else ""
    file_content = await bulk_file.read() if bulk_file and bulk_file.filename else None
    job = job_manager.start(
        "imdb_verifier",
        lambda progress: imdb_verifier_service.verify_bulk(
            bulk_text=bulk_text,
            file_content=file_content,
            filename=filename,
            progress=progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/youtube-release-verifier/start", response_class=HTMLResponse)
async def start_youtube_release_verifier(
    request: Request,
    bulk_text: str = Form(""),
    youtube_api_key: str = Form(""),
    bulk_file: UploadFile | None = File(None),
) -> HTMLResponse:
    filename = bulk_file.filename if bulk_file and bulk_file.filename else ""
    file_content = await bulk_file.read() if bulk_file and bulk_file.filename else None
    job = job_manager.start(
        "youtube_release_verifier",
        lambda progress: _with_imdb_ttcodes(
            youtube_release_verifier_service.verify_bulk(
                bulk_text=bulk_text,
                file_content=file_content,
                filename=filename,
                api_key_override=youtube_api_key,
                progress=progress,
            ),
            progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/movie-trailer-feed/start", response_class=HTMLResponse)
async def start_movie_trailer_feed(request: Request) -> HTMLResponse:
    """Scrape the first two MovieInsider trailer pages. Takes no input at all.

    The page count stays a service-level argument (default 2) rather than a form
    field: the tool is meant to be one button.
    """
    job = job_manager.start(
        "movie_trailer_feed",
        lambda progress: movie_trailer_feed_service.fetch_feed(progress=progress),
    )
    return _progress_response(request, job.to_dict())


@app.post("/excel-validator/validate", response_class=HTMLResponse)
async def validate_excel(
    request: Request,
    workbook: UploadFile = File(...),
    run_by: str = Form(""),
    google_sheet_url: str = Form(""),
    rules_json: str = Form(""),
    rules_file: UploadFile | None = File(None),
) -> HTMLResponse:
    filename = workbook.filename or "uploaded workbook"
    if not filename.lower().endswith((".xlsx", ".xlsm", ".csv")):
        return _validator_error_response(
            request,
            "Upload an .xlsx, .xlsm, or .csv workbook source file.",
        )
    content = await workbook.read()
    ip_address = request.client.host if request.client else "127.0.0.1"
    run_label = run_by.strip() or "-"
    source_label = filename
    if google_sheet_url.strip():
        source_label = f"{filename} + Google Sheet reference"
    if rules_file and rules_file.filename:
        source_label = f"{source_label} + {rules_file.filename}"

    job = validator_job_manager.start(
        lambda progress: _run_excel_validation_job(
            content,
            filename,
            run_label,
            ip_address,
            source_label,
            progress,
        )
    )
    return _validator_progress_response(request, job.to_dict())


@app.get("/excel-validator/progress/{job_id}", response_class=HTMLResponse)
def excel_validator_progress(request: Request, job_id: str) -> HTMLResponse:
    job = validator_job_manager.get(job_id)
    if job is None:
        return _validator_error_response(
            request,
            "This validation job expired. Start a new validation run from the form above.",
        )
    if job.status == "completed" and job.result:
        return templates.TemplateResponse(
            request,
            "partials/validator_result_response.html",
            {
                "result": job.result,
                "recent_validator_runs": validator_history_repository.list_recent(),
            },
        )
    if job.status == "failed":
        return _validator_error_response(
            request,
            job.error_message or "The workbook could not be validated.",
        )
    return _validator_progress_response(request, job.to_dict())


@app.get("/excel-validator/download/{artifact_id}")
def download_validated_workbook(artifact_id: str) -> Response:
    artifact = validator_artifacts.get(artifact_id)
    if not artifact:
        return HTMLResponse(
            "Validated file expired. Please run the validator again.",
            status_code=404,
        )
    filename = artifact.get("filename") or "validated_file"
    return Response(
        content=artifact.get("content", b""),
        media_type=artifact.get("media_type") or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )




def _run_excel_validation_job(
    content: bytes,
    filename: str,
    run_by: str,
    ip_address: str,
    source_label: str,
    progress,
) -> dict:
    result = excel_validator_service.validate_workbook(content, filename, progress=progress)
    result = _register_validated_workbook_artifact(result)
    result = _register_excel_validator_exports(result)
    validated_file = result.get("validated_file") or f"{filename.rsplit('.', 1)[0]}_validated.xlsx"
    run_id = validator_history_repository.add_run(
        result,
        run_by=run_by,
        ip_address=ip_address,
        source_file=source_label,
        validated_file=validated_file,
    )
    result["validator_run_id"] = run_id
    result["run_by"] = run_by
    result["ip_address"] = ip_address
    return result


def _with_imdb_ttcodes(snapshot: dict, progress) -> dict:
    return imdb_service.add_ttcodes_to_snapshot(snapshot, progress=progress)


def _recent_box_office_schedule_snapshots() -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(days=RELEASE_SCHEDULE_CHANGE_HISTORY_LOOKBACK_DAYS)
    snapshots: list[dict] = []
    for tracker_type in ("boxoffice", "release_schedule_changes"):
        snapshots.extend(
            history_repository.list_snapshots(
                tracker_type,
                since=since,
                limit=100,
            )
        )
    return sorted(
        snapshots,
        key=lambda item: (str(item.get("created_at", "")), int(item.get("run_id", 0) or 0)),
        reverse=True,
    )


def _legacy_validate_excel_response(request: Request, content: bytes, filename: str) -> HTMLResponse:
    try:
        result = excel_validator_service.validate_workbook(content, filename)
        result = _register_validated_workbook_artifact(result)
        result = _register_excel_validator_exports(result)
        error_message = ""
    except Exception as exc:
        result = None
        error_message = f"The workbook could not be validated: {exc}"
    return templates.TemplateResponse(
        request,
        "excel_validator.html",
        {
            "result": result,
            "error_message": error_message,
            "tmdb_enabled": bool(settings.tmdb_api_key or settings.tmdb_read_access_token),
            "youtube_api_enabled": bool(settings.youtube_api_key),
            "recent_validator_runs": validator_history_repository.list_recent(),
            "default_rules_json": _default_validator_rules_json(),
        },
    )


@app.post("/tv-premiere-calendar/start", response_class=HTMLResponse)
async def start_tv_calendar(request: Request) -> HTMLResponse:
    date_window = await _date_window_from_request(request)
    if isinstance(date_window, HTMLResponse):
        return date_window
    job = job_manager.start(
        "tv",
        lambda progress: _with_imdb_ttcodes(
            metacritic_parser.fetch_tv_calendar(
                start_date=date_window["start_date"],
                end_date=date_window["end_date"],
                progress=progress,
            ),
            progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/tv-premiere-imdb-series/start", response_class=HTMLResponse)
async def start_imdb_series(request: Request) -> HTMLResponse:
    date_window = await _date_window_from_request(request)
    if isinstance(date_window, HTMLResponse):
        return date_window
    # Prefer the full local IMDb index when enabled; otherwise fall back to the
    # TMDB API path so the tool still works on a hosted free instance.
    if imdb_service.enabled:
        snapshot_fn = imdb_service.fetch_snapshot
    else:
        snapshot_fn = imdb_service.fetch_snapshot_via_tmdb
    job = job_manager.start(
        "imdb",
        lambda progress: snapshot_fn(
            metacritic_parser,
            start_date=date_window["start_date"],
            end_date=date_window["end_date"],
            progress=progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/tv-season-episodes/start", response_class=HTMLResponse)
async def start_tv_season_episodes(request: Request) -> HTMLResponse:
    date_window = await _date_window_from_request(request)
    if isinstance(date_window, HTMLResponse):
        return date_window
    # Prefer the full local IMDb index when enabled; otherwise fall back to the
    # TMDB API path so the tool still fetches ttcodes on a hosted free instance.
    if imdb_service.enabled:
        season_fn = imdb_service.fetch_season_episode_snapshot
    else:
        season_fn = imdb_service.fetch_season_episode_snapshot_via_tmdb
    job = job_manager.start(
        "tv_seasons",
        lambda progress: season_fn(
            metacritic_parser,
            start_date=date_window["start_date"],
            end_date=date_window["end_date"],
            progress=progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/game-release-calendar/start", response_class=HTMLResponse)
async def start_game_calendar(request: Request) -> HTMLResponse:
    date_window = await _date_window_from_request(request)
    if isinstance(date_window, HTMLResponse):
        return date_window
    job = job_manager.start(
        "game",
        lambda progress: _with_imdb_ttcodes(
            metacritic_parser.fetch_game_calendar(
                start_date=date_window["start_date"],
                end_date=date_window["end_date"],
                progress=progress,
            ),
            progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/movie-release-calendar/start", response_class=HTMLResponse)
async def start_movie_calendar(request: Request) -> HTMLResponse:
    date_window = await _date_window_from_request(request)
    if isinstance(date_window, HTMLResponse):
        return date_window
    job = job_manager.start(
        "movie",
        lambda progress: _with_imdb_ttcodes(
            metacritic_parser.fetch_movie_calendar(
                start_date=date_window["start_date"],
                end_date=date_window["end_date"],
                progress=progress,
            ),
            progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/box-office-mojo-movies/start", response_class=HTMLResponse)
async def start_box_office_mojo_movies(request: Request) -> HTMLResponse:
    date_window = await _date_window_from_request(request)
    if isinstance(date_window, HTMLResponse):
        return date_window
    job = job_manager.start(
        "boxoffice",
        lambda progress: _with_imdb_ttcodes(
            box_office_service.fetch_us_movie_releases(
                start_date=date_window["start_date"],
                end_date=date_window["end_date"],
                progress=progress,
            ),
            progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/box-office-weekly-openings/start", response_class=HTMLResponse)
async def start_box_office_weekly_openings(request: Request) -> HTMLResponse:
    date_range = await _optional_date_range_from_request(request)
    if isinstance(date_range, HTMLResponse):
        return date_range
    start_date, end_date = date_range
    job = job_manager.start(
        "boxoffice_recent_opening",
        lambda progress: _with_imdb_ttcodes(
            box_office_service.fetch_recent_us_opening(
                lookback_days=7,
                start_date=start_date,
                end_date=end_date,
                progress=progress,
            ),
            progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.post("/release-schedule-changes/start", response_class=HTMLResponse)
async def start_release_schedule_changes(request: Request) -> HTMLResponse:
    date_range = await _optional_date_range_from_request(request)
    if isinstance(date_range, HTMLResponse):
        return date_range
    today = date.today()
    start_date = date_range[0] or (today - timedelta(days=RELEASE_SCHEDULE_CHANGE_PAST_DAYS))
    end_date = date_range[1] or (today + timedelta(days=RELEASE_SCHEDULE_CHANGE_FUTURE_DAYS))
    job = job_manager.start(
        "release_schedule_changes",
        lambda progress: _with_imdb_ttcodes(
            box_office_service.fetch_release_schedule_changes(
                previous_snapshots=_recent_box_office_schedule_snapshots(),
                start_date=start_date,
                end_date=end_date,
                history_lookback_days=RELEASE_SCHEDULE_CHANGE_HISTORY_LOOKBACK_DAYS,
                progress=progress,
            ),
            progress,
        ),
    )
    return _progress_response(request, job.to_dict())


@app.get("/debug/bom-changes")
async def debug_bom_changes() -> Response:
    """Diagnostics: what this server receives from Box Office Mojo's Changes page."""
    from bs4 import BeautifulSoup
    from app.services.box_office_mojo import BOX_OFFICE_MOJO_CHANGES_URL, _parse_changes_page

    info: dict = {"url": BOX_OFFICE_MOJO_CHANGES_URL, "server_today": date.today().isoformat()}
    try:
        response = http_client.session.get(
            BOX_OFFICE_MOJO_CHANGES_URL, timeout=http_client.timeout_seconds, allow_redirects=True
        )
        html = response.text
        soup = BeautifulSoup(html, "html.parser")
        rows, oldest, next_href = _parse_changes_page(html)
        from app.services.box_office_mojo import _find_prerelease_href
        change_links = sorted(
            {
                f"{a.get_text(' ', strip=True)[:40]} -> {a.get('href')}"
                for a in soup.find_all("a")
                if "changes" in (a.get("href") or "").lower()
                or "release" in a.get_text(" ", strip=True).lower()
            }
        )[:40]
        table = None
        for candidate in soup.find_all("table"):
            text = candidate.get_text(" ", strip=True).lower()
            if "old date" in text and "new date" in text:
                table = candidate
                break
        info.update(
            {
                "status_code": response.status_code,
                "final_url": response.url,
                "bytes": len(html),
                "title": soup.title.get_text(strip=True) if soup.title else "",
                "tables": len(soup.find_all("table")),
                "tr_rows": len(soup.find_all("tr")),
                "parsed_rows": len(rows),
                "posted_newest": max((r["_posted"] for r in rows), default=None),
                "posted_oldest": oldest,
                "next_href": next_href,
                "prerelease_href": _find_prerelease_href(soup),
                "change_links": change_links,
                "first_raw_rows": [str(tr)[:1200] for tr in soup.find_all("tr")[:12]],
                "first_parsed_rows": [
                    {k: v for k, v in r.items() if k != "_posted"} for r in rows[:8]
                ],
                "changes_table_html_start": str(table)[:6000] if table is not None else "",
                "page_html_start": "" if table is not None else html[:4000],
            }
        )
    except Exception as exc:  # pragma: no cover - diagnostics only
        info["error"] = f"{exc.__class__.__name__}: {exc}"
    return Response(json.dumps(info, indent=2, default=str), media_type="application/json")


@app.post("/billboard-artist-100/start", response_class=HTMLResponse)
async def start_billboard_artist_100(request: Request) -> HTMLResponse:
    job = job_manager.start(
        "billboard_artist_100",
        lambda progress: billboard_service.fetch_artist_100(progress=progress),
    )
    return _progress_response(request, job.to_dict())


@app.get("/progress/{job_id}", response_class=HTMLResponse)
def progress(request: Request, job_id: str) -> HTMLResponse:
    job = job_manager.get(job_id)
    if job is None:
        return _error_response(
            request,
            "Tracker run expired",
            "This in-memory job expired. Completed runs can still be opened from Recent tracker runs.",
        )

    job_dict = job.to_dict()
    if job.status == "completed" and (job.run_id or job.result):
        # The finished result is kept in SQLite (not in memory); load a fresh copy - no deepcopy needed.
        snapshot = history_repository.get_run(job.run_id) if job.run_id else deepcopy(job.result)
        if snapshot is None:
            return _error_response(request, "Run not found", "That run is no longer available in SQLite.")
        snapshot = export_service.register_snapshot_exports(_ensure_metacritic_links(snapshot))
        return _result_response(request, snapshot, oob_history=True, release=True)
    if job.status == "failed":
        return _error_response(
            request,
            "Tracker run failed",
            job.error_message or "The tracker hit an unexpected error.",
        )
    return _progress_response(request, job_dict)


@app.get("/history/{run_id}", response_class=HTMLResponse)
def history(request: Request, run_id: int) -> HTMLResponse:
    snapshot = history_repository.get_run(run_id)
    if snapshot is None:
        return _error_response(
            request,
            "Run not found",
            "That historical run is no longer available in SQLite.",
        )
    snapshot = export_service.register_snapshot_exports(_ensure_metacritic_links(snapshot))
    return _result_response(request, snapshot, oob_history=False, release=True)


@app.get("/export/{export_id}/{fmt}")
def export(export_id: str, fmt: str) -> Response:
    response = export_service.render_export(export_id, fmt)
    release_memory()
    return response


def _progress_response(request: Request, job: dict) -> HTMLResponse:
    return templates.TemplateResponse(request, "partials/progress.html", {"job": job})


def _validator_progress_response(request: Request, job: dict) -> HTMLResponse:
    return templates.TemplateResponse(request, "partials/validator_progress.html", {"job": job})


def _validator_error_response(request: Request, message: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "partials/validator_error.html",
        {
            "message": message,
        },
    )


def _register_validated_workbook_artifact(result: dict) -> dict:
    workbook_bytes = result.pop("validated_workbook_bytes", None)
    validated_filename = result.get("validated_filename") or f"{result.get('filename', 'workbook').rsplit('.', 1)[0]}_validated.xlsx"
    result["validated_file"] = validated_filename
    if workbook_bytes:
        artifact_id = uuid.uuid4().hex
        validator_artifacts.set(
            artifact_id,
            {
                "filename": validated_filename,
                "content": workbook_bytes,
                "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            },
        )
        result["validated_workbook_id"] = artifact_id
    return result


def _register_excel_validator_exports(result: dict) -> dict:
    if not result.get("issues"):
        return result
    snapshot = {
        "tracker_type": "excel_validator",
        "title": f"Excel Validator Report - {result['filename']}",
        "sections": [
            {
                "key": "issues",
                "title": f"Excel Validator Report - {result['filename']}",
                "columns": result["report_columns"],
                "rows": result["issues"],
                "supports_google": False,
            }
        ],
    }
    snapshot = export_service.register_snapshot_exports(snapshot)
    result["export_id"] = snapshot["sections"][0]["export_id"]
    return result


def _default_validator_rules_json() -> str:
    return json.dumps(
        {
            "rules": [
                {
                    "sheet": "*",
                    "column": "title",
                    "check": "not_blank_and_not_placeholder",
                    "tokens": ["#NA", "N/A"],
                    "message": "Title cannot be blank, #NA, or N/A.",
                },
                {
                    "sheet": "*",
                    "column": "title_category",
                    "check": "approved_category",
                    "message": "title_category must be present and approved.",
                },
                {
                    "sheet": "*",
                    "column": "brand_set",
                    "check": "dar_or_competitive_brand_set",
                    "message": "DAR titles need Pristine DAR Brands; other titles need Competitive View.",
                },
                {
                    "sheet": "*",
                    "column": "imdb_id",
                    "alternate_column": "imdb_url",
                    "check": "lookup_imdb_ttcode_from_title",
                    "applies_to": ["Movies", "TV Shows"],
                    "message": "IMDb ttcode or IMDb title URL is checked and suggested from the row title.",
                },
                {
                    "sheet": "*",
                    "column": "metacritic_url",
                    "check": "lookup_metacritic_url_from_title",
                    "applies_to": ["Movies", "TV Shows"],
                    "message": "Metacritic URL is checked and suggested from the row title.",
                },
                {
                    "sheet": "*",
                    "column": "youtube_url",
                    "check": "youtube_url_or_channel_pipe_title",
                    "message": "Use a YouTube URL or channel URL|title.",
                },
                {
                    "sheet": "*",
                    "column": "youtube_channel_company",
                    "check": "verify_youtube_channel_with_data_api",
                    "requires": "YOUTUBE_API_KEY",
                    "message": "Validate YouTube channel URL, handle, username, or channel id with YouTube Data API v3.",
                },
                {
                    "sheet": "*",
                    "column": "wikipedia_url",
                    "check": "wikidata_english_wikipedia_url_matches_title",
                    "accepted_host": "en.wikipedia.org",
                    "example": "https://en.wikipedia.org/wiki/A_Place_in_Hell",
                    "message": "Wikipedia URLs must be English Wikipedia article URLs and should match the English Wikipedia sitelink returned by Wikidata for the row title.",
                },
                {
                    "sheet": "*",
                    "column": "url_managers",
                    "check": "contains_companies_and_platform_accounts",
                    "company_column": "companies",
                    "exclude_company_values": ["Unknown", "Pristine Brand"],
                    "platform_columns": [
                        "facebook_page",
                        "youtube_channel_company",
                        "instagram_account",
                        "twitter_account",
                        "tiktok_account",
                        "threads_account",
                    ],
                    "message": "url_managers must include non-excluded companies and platform accounts present elsewhere in the row.",
                },
            ]
        },
        indent=2,
    )


def _result_response(request: Request, snapshot: dict, oob_history: bool, release: bool = False) -> HTMLResponse:
    response = templates.TemplateResponse(
        request,
        "partials/result_response.html",
        {
            "snapshot": snapshot,
            "recent_runs": history_repository.list_recent(),
            "oob_history": oob_history,
        },
    )
    if release:                 # the page only shows 200 rows; drop the full run loaded from SQLite right away
        snapshot.clear()
        release_memory()
    return response


def _load_run_for_export(run_id: int) -> dict | None:
    snapshot = history_repository.get_run(run_id)
    return _ensure_metacritic_links(snapshot) if snapshot else None


def _ensure_metacritic_links(snapshot: dict) -> dict:
    tracker_type = snapshot.get("tracker_type", "")
    if tracker_type not in {"tv", "imdb", "tv_seasons", "game", "movie"}:
        return snapshot

    if tracker_type == "game":
        default_media_type = "game"
    elif tracker_type == "movie":
        default_media_type = "movie"
    else:
        default_media_type = "tv"
    for section in snapshot.get("sections", []):
        columns = section.get("columns")
        if not isinstance(columns, list):
            continue

        if tracker_type == "tv_seasons":
            _ensure_column(columns, "metacritic_url", after="imdb_id")
            for row in section.get("rows", []):
                row["metacritic_url"] = row.get("metacritic_url") or metacritic_url_for_row(
                    {
                        "title": row.get("title", ""),
                        "Source URL": row.get("Source URL", ""),
                        "Metacritic URL": row.get("Metacritic URL", ""),
                    },
                    default_media_type=default_media_type,
                )
            continue

        _ensure_column(columns, "Metacritic URL", after="Source URL")
        for row in section.get("rows", []):
            row["Metacritic URL"] = row.get("Metacritic URL") or metacritic_url_for_row(
                row,
                default_media_type=default_media_type,
            )
    return snapshot


def _ensure_column(columns: list[str], column: str, after: str = "") -> None:
    if column in columns:
        return
    if after and after in columns:
        columns.insert(columns.index(after) + 1, column)
    else:
        columns.append(column)


def _error_response(request: Request, title: str, message: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "partials/error.html",
        {
            "title": title,
            "message": message,
        },
    )


async def _optional_date_range_from_request(
    request: Request,
) -> tuple[date | None, date | None] | HTMLResponse:
    """Parse an optional start/end date range from a posted form.

    Both ``custom_start_date`` and ``custom_end_date`` are optional. When both are
    blank the caller falls back to its own default window; when supplied they are
    validated for format and ordering. Returns a ``(start, end)`` tuple (either may
    be ``None``) or an error response.
    """
    form = _decode_urlencoded_form(await request.body())
    raw_start = (form.get("custom_start_date", "") or "").strip()
    raw_end = (form.get("custom_end_date", "") or "").strip()
    try:
        start_date = date.fromisoformat(raw_start) if raw_start else None
        end_date = date.fromisoformat(raw_end) if raw_end else None
    except ValueError:
        return _error_response(
            request,
            "Invalid date range",
            "Custom dates must use YYYY-MM-DD format.",
        )
    if start_date and end_date and end_date < start_date:
        return _error_response(
            request,
            "Invalid date range",
            "Custom end date must be the same as or later than the start date.",
        )
    return start_date, end_date


async def _date_window_from_request(request: Request) -> dict[str, date] | HTMLResponse:
    form = _decode_urlencoded_form(await request.body())
    try:
        return _resolve_date_window(
            form.get("date_window", "current"),
            form.get("custom_start_date", ""),
            form.get("custom_end_date", ""),
        )
    except ValueError as exc:
        return _error_response(request, "Invalid date range", str(exc))


def _decode_urlencoded_form(raw_body: bytes) -> dict[str, str]:
    parsed = parse_qs(raw_body.decode("utf-8"), keep_blank_values=True)
    return {key: values[-1] if values else "" for key, values in parsed.items()}


def _resolve_date_window(window: str, custom_start: str, custom_end: str) -> dict[str, date]:
    today = date.today()
    window = (window or "current").strip()
    if window == "current":
        return {"start_date": today, "end_date": today}
    if window == "next_7":
        return {"start_date": today, "end_date": today + timedelta(days=7)}
    if window == "one_year":
        return {"start_date": today, "end_date": today + timedelta(days=365)}
    if window != "custom":
        raise ValueError("Choose Current date, Next 7 days, One year, or Custom date range.")

    if not custom_start or not custom_end:
        raise ValueError("Custom date range needs both a start date and an end date.")
    try:
        start_date = date.fromisoformat(custom_start)
        end_date = date.fromisoformat(custom_end)
    except ValueError as exc:
        raise ValueError("Custom dates must use YYYY-MM-DD format.") from exc
    if end_date < start_date:
        raise ValueError("Custom end date must be the same as or later than the start date.")
    return {"start_date": start_date, "end_date": end_date}
