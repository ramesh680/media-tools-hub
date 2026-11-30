from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlsplit
import json
import re

from bs4 import BeautifulSoup
from dateutil import parser as date_parser

from app.models import (
    BOX_OFFICE_COLUMNS,
    BOX_OFFICE_OPENING_COLUMNS,
    BOX_OFFICE_RECENT_OPENING_COLUMNS,
    BOX_OFFICE_RELEASE_DATE_CHANGE_COLUMNS,
    BOX_OFFICE_SCHEDULE_CHANGE_COLUMNS,
    utc_now_iso,
)
from app.services.http_client import HttpClient


BOX_OFFICE_MOJO_CALENDAR_URL = "https://www.boxofficemojo.com/calendar/"
BOX_OFFICE_MOJO_CHANGES_URL = "https://www.boxofficemojo.com/calendar/changes/"
# Safety cap so a run never walks the entire 10k+ change archive; each page holds
# ~30 changes and the page is sorted newest-first, so we stop as soon as a page's
# oldest change predates the scan floor.
BOX_OFFICE_MOJO_CHANGES_MAX_PAGES = 40
# A change that moves a release INTO (or out of) the selected window can have been
# posted well before the window starts (e.g. a December date set in mid-November).
# We therefore keep reading this many days of posted changes before the window
# start, so release-date matches are not missed.
BOX_OFFICE_MOJO_CHANGES_RELEASE_MATCH_LOOKBACK_DAYS = 60
BOX_OFFICE_MOJO_TITLE_URL = "https://www.boxofficemojo.com/title/"
BOX_OFFICE_MOJO_RELEASE_URL = "https://www.boxofficemojo.com/release/"
BOX_OFFICE_MOJO_WEEKEND_BY_DATE_URL = "https://www.boxofficemojo.com/weekend/by-date/"
IMDB_SUGGESTION_URL = "https://v2.sg.media-imdb.com/suggestion/{first}/{query}.json"

ProgressCallback = Callable[[int, str], None]

# Regex patterns (built without inline backslash literals in edits).
RELEASE_ID_PATTERN = "/release/(rl" + chr(92) + "d+)"
NON_ALNUM_PATTERN = "[^a-z0-9]+"
DIGITS_PATTERN = chr(92) + "d+"


class BoxOfficeMojoService:
    def __init__(self, http_client: HttpClient) -> None:
        self.http_client = http_client
        # Weekend chart rank lookups are cached by weekend-ending Sunday so a single
        # run only fetches each weekend page once even when many films share a weekend.
        self._weekend_rank_cache: dict[str, dict[str, dict[str, str]]] = {}

    def fetch_us_movie_releases(
        self,
        today: date | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        progress: ProgressCallback | None = None,
    ) -> dict:
        today = today or date.today()
        start_date = start_date or today - timedelta(days=7)
        end_date = end_date or today
        if end_date < start_date:
            raise ValueError("End date must be the same as or later than the start date.")
        calendar_url = urljoin(BOX_OFFICE_MOJO_CALENDAR_URL, f"{start_date.isoformat()}/")
        if progress:
            progress(8, "Fetching Box Office Mojo domestic release schedule")
        html = self.http_client.get_text(calendar_url)
        if progress:
            progress(28, "Parsing US movie releases for the selected date window")
        rows = self.parse_calendar(html, start_date=start_date, end_date=end_date)

        total = max(len(rows), 1)
        enriched_rows: list[dict[str, str]] = []
        for index, row in enumerate(rows, start=1):
            if progress:
                percent = 28 + int((index / total) * 55)
                progress(min(percent, 83), f"Fetching Box Office Mojo details for {row['Title Name']}")
            enriched_rows.append(self.enrich_release(row))

        enriched_rows.sort(key=lambda item: (item["Release Date"], item["Title Name"].lower()))
        if progress:
            progress(90, "Preparing Box Office Mojo release snapshot")

        return {
            "tracker_type": "boxoffice",
            "title": "Box Office Mojo US Movie Releases",
            "created_at": utc_now_iso(),
            "source_url": calendar_url,
            "summary": (
                f"Scanned Box Office Mojo domestic releases from {start_date.isoformat()} "
                f"through {end_date.isoformat()} and enriched each public release page with Opening "
                "and Widest Release when available."
            ),
            "sections": [
                {
                    "key": "boxoffice",
                    "title": "US Movie Releases",
                    "columns": BOX_OFFICE_COLUMNS,
                    "rows": enriched_rows,
                    "row_count": len(enriched_rows),
                    "supports_google": True,
                }
            ],
        }

    def attach_recent_release_date_changes(
        self,
        snapshot: dict[str, Any],
        previous_snapshots: list[dict[str, Any]],
        lookback_days: int = 14,
    ) -> dict[str, Any]:
        change_rows = _release_date_change_rows(snapshot, previous_snapshots)
        snapshot.setdefault("sections", []).append(
            {
                "key": "boxoffice_release_date_changes",
                "title": f"Release Date Changes Detected in Last {lookback_days} Days",
                "columns": BOX_OFFICE_RELEASE_DATE_CHANGE_COLUMNS[:],
                "rows": change_rows,
                "row_count": len(change_rows),
                "supports_google": True,
            }
        )
        history_note = (
            f"Release Date Changes compares this run with saved Box Office Mojo runs from the last "
            f"{lookback_days} days, so it will be empty until at least one earlier Box Office Mojo run exists."
        )
        summary = str(snapshot.get("summary", "") or "").strip()
        if history_note not in summary:
            snapshot["summary"] = f"{summary} {history_note}".strip()
        return snapshot

    def fetch_release_schedule_changes(
        self,
        today: date | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        lookback_days: int = 7,
        progress: ProgressCallback | None = None,
        # Accepted for backward compatibility with older callers; no longer used
        # now that changes come straight from Box Office Mojo's Changes page
        # instead of being diffed against saved runs.
        previous_snapshots: list[dict[str, Any]] | None = None,
        history_lookback_days: int | None = None,
    ) -> dict[str, Any]:
        """Read Box Office Mojo's dedicated domestic Release Schedule Changes page
        and return every change relevant to the requested window.

        Window resolution:
          * both start and end given  -> that exact range
          * only a start given        -> start .. today
          * nothing given             -> the last ``lookback_days`` days (default 7)

        A change is included when EITHER
          * it was posted on Box Office Mojo inside the window, OR
          * its old or new release date falls inside the window.
        The second rule matters because the default window ("last 7 days through
        the next 30 days") and any custom future range describe *release* dates:
        a film moved from Dec 20 to Dec 4 must show up even when Box Office Mojo
        logged that move three weeks ago.
        """
        today = today or date.today()
        if start_date and end_date:
            window_start, window_end = start_date, end_date
        elif start_date and not end_date:
            window_start, window_end = start_date, today
        else:
            span = max(1, lookback_days)
            window_start, window_end = today - timedelta(days=span - 1), today
        if window_end < window_start:
            raise ValueError("End date must be the same as or later than the start date.")

        # Read back far enough to find older postings that touch release dates
        # inside the window, never past the archive cap.
        scan_floor = min(window_start, today) - timedelta(
            days=BOX_OFFICE_MOJO_CHANGES_RELEASE_MATCH_LOOKBACK_DAYS
        )

        if progress:
            progress(8, "Opening Box Office Mojo release schedule changes")

        collected: list[dict[str, Any]] = []
        scanned: list[dict[str, Any]] = []
        first_page_rows: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str, str, str]] = set()
        pages = 0
        start_urls: list[str] = [BOX_OFFICE_MOJO_CHANGES_URL]
        view_index = 0
        while view_index < len(start_urls) and pages < BOX_OFFICE_MOJO_CHANGES_MAX_PAGES:
            page_url: str | None = start_urls[view_index]
            view_pages = 0
            carried_posted: date | None = None
            while page_url and pages < BOX_OFFICE_MOJO_CHANGES_MAX_PAGES:
                html = self.http_client.get_text(page_url)
                page_rows, oldest_on_page, next_href = _parse_changes_page(
                    html, initial_posted=carried_posted
                )
                if pages == 0:
                    if not page_rows:
                        # The first page always lists ~30 changes; none parsed means
                        # a block page or a layout change, not "no changes".
                        raise RuntimeError(_describe_unparsed_page(html))
                    first_page_rows = [dict(row) for row in page_rows]
                    # Upcoming films can sit in a separate "Pre-release titles"
                    # view; read it too.
                    prerelease = _find_prerelease_href(BeautifulSoup(html, "html.parser"))
                    if prerelease:
                        prerelease_url = urljoin(BOX_OFFICE_MOJO_CHANGES_URL, prerelease)
                        if prerelease_url not in start_urls:
                            start_urls.append(prerelease_url)
                if page_rows:
                    carried_posted = page_rows[-1]["_posted"]
                for row in page_rows:
                    key = (row["Release"], row["Scale"], row["Old Date"], row["New Date"], row["Change Posted"])
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    scanned.append(row)
                    if row["_posted"] < scan_floor:
                        continue
                    match_reason = _change_match_reason(row, window_start, window_end)
                    if match_reason:
                        row["Matched On"] = match_reason
                        collected.append(row)
                pages += 1
                view_pages += 1
                if progress:
                    progress(
                        min(85, 20 + pages * 3),
                        f"Reading changes (page {pages}, {len(collected)} matching so far)",
                    )
                # Newest-first: once a page's oldest change predates the scan
                # floor, nothing further back in this view is worth reading.
                if oldest_on_page is not None and oldest_on_page < scan_floor:
                    break
                page_url = urljoin(page_url, next_href) if next_href else None
            view_index += 1

        collected.sort(key=lambda item: (item["_posted"], item["Release"].lower()), reverse=True)
        change_rows = [
            {key: value for key, value in row.items() if key != "_posted"}
            for row in collected
        ]

        if progress:
            progress(92, "Formatting results")

        change_count = len(change_rows)
        posted_seen = [row["_posted"] for row in scanned]
        scan_note = (
            f" Scanned {pages} page{'' if pages == 1 else 's'} ({len(scanned)} changes, posted "
            f"{min(posted_seen).isoformat()} to {max(posted_seen).isoformat()})."
            if posted_seen
            else f" Scanned {pages} page{'' if pages == 1 else 's'} (no changes read)."
        )
        sections = [
            {
                "key": "release_schedule_changes",
                "title": "Release Schedule Changes",
                "columns": BOX_OFFICE_SCHEDULE_CHANGE_COLUMNS[:],
                "rows": change_rows,
                "row_count": change_count,
                "supports_google": True,
            }
        ]
        if change_count == 0 and first_page_rows:
            # Show what Box Office Mojo actually returned, so an empty result can
            # be told apart from a scraping problem.
            reference_rows = []
            for row in first_page_rows:
                row = {key: value for key, value in row.items() if key != "_posted"}
                row["Matched On"] = "Not in range (latest changes, for reference)"
                reference_rows.append(row)
            sections.append(
                {
                    "key": "release_schedule_changes_reference",
                    "title": "Latest changes on Box Office Mojo (first page, unfiltered)",
                    "columns": BOX_OFFICE_SCHEDULE_CHANGE_COLUMNS[:],
                    "rows": reference_rows,
                    "row_count": len(reference_rows),
                    "supports_google": True,
                }
            )
        return {
            "tracker_type": "release_schedule_changes",
            "title": "Release Schedule Changes",
            "created_at": utc_now_iso(),
            "source_url": BOX_OFFICE_MOJO_CHANGES_URL,
            "summary": (
                f"Domestic release schedule changes from Box Office Mojo for "
                f"{window_start.isoformat()} to {window_end.isoformat()} "
                f"({change_count} change{'' if change_count == 1 else 's'}): changes posted in that range, "
                "plus any change whose old or new release date falls in that range (checked against "
                f"postings from the previous {BOX_OFFICE_MOJO_CHANGES_RELEASE_MATCH_LOOKBACK_DAYS} days). "
                "Each row is taken directly from Box Office Mojo's Schedule Changes page and shows the "
                "release, its distributor, scale, the old and new release dates, and the date the change "
                "was posted. \"New\" in the Old Date column marks a title newly added to the schedule, and "
                "Matched On says why the row was included." + scan_note
            ),
            "sections": sections,
        }

    def parse_calendar(self, html: str, start_date: date, end_date: date) -> list[dict[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        rows: list[dict[str, str]] = []
        current_date: date | None = None
        for table_row in soup.find_all("tr"):
            cells = table_row.find_all(["td", "th"])
            if not cells:
                continue
            if len(cells) == 1:
                parsed_date = _try_parse_release_date(cells[0].get_text(" ", strip=True))
                if parsed_date:
                    current_date = parsed_date
                continue
            if len(cells) < 3 or current_date is None:
                continue
            if not (start_date <= current_date <= end_date):
                continue

            release_cell = cells[0]
            title_link = _first_release_link(release_cell)
            title = _clean_text(title_link.get_text(" ", strip=True)) if title_link else ""
            if not title:
                title = _fallback_title(release_cell)
            if not title:
                continue

            source_url = urljoin(BOX_OFFICE_MOJO_CALENDAR_URL, title_link.get("href", "")) if title_link else ""
            rows.append(
                {
                    "Title Name": title,
                    "Distributor": _clean_text(cells[1].get_text(" ", strip=True)),
                    "Scale": _clean_text(cells[2].get_text(" ", strip=True)),
                    "Release Date": current_date.isoformat(),
                    "Opening": "",
                    "Widest Release": "",
                    "Genre": _extract_calendar_genre(release_cell, title),
                    "Running Time": _extract_running_time(release_cell.get_text(" ", strip=True)),
                    "Source URL": source_url,
                    "Other Details": _extract_cast_details(release_cell.get_text(" ", strip=True)),
                }
            )
        return _dedupe_rows(rows)

    def enrich_release(self, row: dict[str, str]) -> dict[str, str]:
        source_url = row.get("Source URL", "")
        if not source_url:
            return row
        try:
            html = self.http_client.get_text(source_url)
        except Exception as exc:
            row["Other Details"] = _append_detail(row.get("Other Details", ""), f"Detail fetch failed: {exc}")
            return row

        soup = BeautifulSoup(html, "html.parser")
        row["Opening"] = _extract_detail_value(soup, "Opening") or row.get("Opening", "")
        row["Widest Release"] = _extract_detail_value(soup, "Widest Release") or row.get("Widest Release", "")
        row["Running Time"] = _extract_detail_value(soup, "Running Time") or row.get("Running Time", "")
        detail_genres = _extract_detail_value(soup, "Genres")
        if detail_genres:
            row["Genre"] = _clean_text(detail_genres)
        return row

    def fetch_opening_box_office(
        self,
        titles_text: str,
        progress: ProgressCallback | None = None,
    ) -> dict:
        titles = _parse_title_lines(titles_text)
        if not titles:
            raise ValueError("Enter at least one movie title, one per line.")

        if progress:
            progress(5, "Looking up movie titles on Box Office Mojo")

        rows: list[dict[str, str]] = []
        total = len(titles)
        for index, title in enumerate(titles, start=1):
            if progress:
                percent = 5 + int((index / total) * 88)
                progress(min(percent, 93), f"Fetching opening box office for {title}")
            rows.append(self.lookup_opening_for_title(title))

        if progress:
            progress(95, "Preparing opening weekend snapshot")

        return {
            "tracker_type": "boxoffice_opening",
            "title": "Box Office Mojo Opening Weekend Lookup",
            "created_at": utc_now_iso(),
            "source_url": BOX_OFFICE_MOJO_TITLE_URL,
            "summary": (
                f"Looked up {total} movie title(s) on Box Office Mojo and pulled the domestic opening "
                "weekend gross and the opening theater count for each. Titles are matched to Box Office "
                "Mojo pages by IMDb title search, so verify the Matched Title and read the Lookup Note."
            ),
            "sections": [
                {
                    "key": "boxoffice_opening",
                    "title": "Opening Weekend Gross & Theater Count",
                    "columns": BOX_OFFICE_OPENING_COLUMNS,
                    "rows": rows,
                    "row_count": len(rows),
                    "supports_google": True,
                }
            ],
        }

    def lookup_opening_for_title(self, title: str) -> dict[str, str]:
        row = {column: "" for column in BOX_OFFICE_OPENING_COLUMNS}
        row["Input Title"] = title

        try:
            match = self._best_movie_match(title)
        except Exception as exc:
            row["Lookup Note"] = f"IMDb title search failed: {exc}"
            return row

        if not match:
            row["Lookup Note"] = "No matching movie found on IMDb title search."
            return row

        ttcode = match.get("id", "")
        row["Matched Title"] = _clean_text(str(match.get("l", "")))
        row["Year"] = str(match.get("y", "") or "")
        title_url = urljoin(BOX_OFFICE_MOJO_TITLE_URL, f"{ttcode}/")
        row["Source URL"] = title_url

        try:
            html = self.http_client.get_text(title_url)
        except Exception as exc:
            row["Lookup Note"] = f"Box Office Mojo page fetch failed: {exc}"
            return row

        soup = BeautifulSoup(html, "html.parser")
        row["Domestic Total Gross"] = _extract_domestic_total(soup)
        release_url = _domestic_release_url(soup)

        # The title page only lists the opening gross; the release page also lists
        # the opening theater count and widest release, so prefer it when available.
        if release_url:
            row["Source URL"] = release_url
            try:
                release_html = self.http_client.get_text(release_url)
            except Exception as exc:
                row["Lookup Note"] = f"Release page fetch failed: {exc}"
                opening_detail = _extract_detail_value(soup, "Domestic Opening")
                row["Opening Gross"] = _parse_money(opening_detail)
                return row
            release_soup = BeautifulSoup(release_html, "html.parser")
            opening_detail = _extract_detail_value(release_soup, "Opening")
            row["Opening Gross"] = _parse_money(opening_detail)
            row["Opening Theaters"] = _parse_theaters(opening_detail)
            row["Widest Release Theaters"] = _parse_theaters(
                _extract_detail_value(release_soup, "Widest Release")
            )
            if not row["Domestic Total Gross"]:
                row["Domestic Total Gross"] = _extract_domestic_total(release_soup)
        else:
            opening_detail = _extract_detail_value(soup, "Domestic Opening")
            row["Opening Gross"] = _parse_money(opening_detail)

        if not row["Opening Gross"] and not row["Opening Theaters"]:
            row["Lookup Note"] = "Matched a Box Office Mojo page, but no domestic opening figures were listed."
        else:
            row["Lookup Note"] = "OK"
        return row

    def _best_movie_match(self, title: str) -> dict[str, Any] | None:
        suggestions = self._imdb_suggestions(title)
        movies = [item for item in suggestions if str(item.get("qid", "")) == "movie" and item.get("id")]
        if movies:
            return movies[0]
        for item in suggestions:
            if item.get("id"):
                return item
        return None

    def _imdb_suggestions(self, title: str) -> list[dict[str, Any]]:
        normalized = re.sub(r"\s+", "_", title.strip())
        first = next((char for char in title.strip().lower() if char.isalnum()), "x")
        url = IMDB_SUGGESTION_URL.format(first=first, query=quote(normalized))
        payload = self.http_client.get_text(url)
        data = json.loads(payload)
        results = data.get("d", [])
        return [item for item in results if isinstance(item, dict)]

    def fetch_recent_us_opening(
        self,
        today: date | None = None,
        lookback_days: int = 7,
        start_date: date | None = None,
        end_date: date | None = None,
        progress: ProgressCallback | None = None,
    ) -> dict:
        today = today or date.today()
        # By default: last `lookback_days` days, excluding today. E.g. on 2026-06-16
        # this covers 2026-06-09 through 2026-06-15. When an explicit start/end date
        # range is supplied (from the date-range picker) those bounds are used as-is.
        if start_date is None and end_date is None:
            end_date = today - timedelta(days=1)
            start_date = today - timedelta(days=lookback_days)
        else:
            start_date = start_date or (today - timedelta(days=lookback_days))
            end_date = end_date or (today - timedelta(days=1))
        if end_date < start_date:
            raise ValueError("End date must be the same as or later than the start date.")
        calendar_url = urljoin(BOX_OFFICE_MOJO_CALENDAR_URL, f"{start_date.isoformat()}/")

        if progress:
            progress(8, "Fetching Box Office Mojo schedule for the selected US release window")
        html = self.http_client.get_text(calendar_url)
        if progress:
            progress(25, f"Parsing US movie releases from {start_date.isoformat()} to {end_date.isoformat()}")
        calendar_rows = self.parse_calendar(html, start_date=start_date, end_date=end_date)

        total = max(len(calendar_rows), 1)
        rows: list[dict[str, str]] = []
        for index, calendar_row in enumerate(calendar_rows, start=1):
            if progress:
                percent = 25 + int((index / total) * 60)
                progress(min(percent, 85), f"Fetching opening gross & theaters for {calendar_row['Title Name']}")
            rows.append(self._recent_opening_row(calendar_row))

        rows.sort(key=lambda item: (item["Release Date"], item["Title Name"].lower()))
        if progress:
            progress(92, "Preparing opening collections snapshot for LF update")

        return {
            "tracker_type": "boxoffice_recent_opening",
            "title": "Last Week's US Box Office Openings",
            "created_at": utc_now_iso(),
            "source_url": calendar_url,
            "summary": (
                f"US theatrical releases from {start_date.isoformat()} through {end_date.isoformat()}, "
                "with each film's domestic opening box office collection, opening theater count, and its "
                "domestic opening-weekend rank pulled from its Box Office Mojo release page and the matching "
                "weekend chart for the weekly ListenFirst update. Very recent releases may show blank figures "
                "until Box Office Mojo posts opening numbers. Use the CSV or Excel export above to download the table."
            ),
            "sections": [
                {
                    "key": "boxoffice_recent_opening",
                    "title": f"Opening Collections, Theater Counts & Weekend Rank ({start_date.isoformat()} to {end_date.isoformat()})",
                    "columns": BOX_OFFICE_RECENT_OPENING_COLUMNS,
                    "rows": rows,
                    "row_count": len(rows),
                    "supports_google": True,
                }
            ],
        }

    def _recent_opening_row(self, calendar_row: dict[str, str]) -> dict[str, str]:
        row = {
            "Title Name": calendar_row.get("Title Name", ""),
            "Distributor": calendar_row.get("Distributor", ""),
            "Release Date": calendar_row.get("Release Date", ""),
            "Opening Gross": "",
            "Opening Theaters": "",
            "Domestic Opening Weekend Rank": "",
            "Source URL": calendar_row.get("Source URL", ""),
        }
        source_url = row["Source URL"]
        if not source_url:
            return row
        try:
            html = self.http_client.get_text(source_url)
        except Exception:
            html = ""
        if html:
            soup = BeautifulSoup(html, "html.parser")
            opening_detail = _extract_detail_value(soup, "Opening")
            row["Opening Gross"] = _parse_money(opening_detail)
            row["Opening Theaters"] = _parse_theaters(opening_detail)
            if not row["Opening Theaters"]:
                row["Opening Theaters"] = _parse_theaters(_extract_detail_value(soup, "Widest Release"))

        # Read the release page's own "Domestic Weekend" tab (the table the user
        # pointed at: /release/rl#######/weekend/). Its opening-weekend row lists
        # the Rank, Weekend gross and Theaters directly, so it is the authoritative
        # source for the opening-weekend rank and a reliable backfill for the
        # gross/theater figures when the summary page omits them.
        weekend_stats = self._release_weekend_tab_stats(source_url)
        if weekend_stats.get("rank"):
            row["Domestic Opening Weekend Rank"] = weekend_stats["rank"]
        if not row["Opening Gross"] and weekend_stats.get("weekend_gross"):
            row["Opening Gross"] = weekend_stats["weekend_gross"]
        if not row["Opening Theaters"] and weekend_stats.get("theaters"):
            row["Opening Theaters"] = weekend_stats["theaters"]

        # Fall back to the weekend-by-date chart lookup only if the release page's
        # own weekend tab did not yield a rank.
        if not row["Domestic Opening Weekend Rank"]:
            row["Domestic Opening Weekend Rank"] = self._domestic_opening_weekend_rank(row)
        return row

    def _release_weekend_tab_stats(self, source_url: str) -> dict[str, str]:
        """Fetch and parse the release page's Domestic Weekend tab.

        Returns {"rank": ..., "weekend_gross": ..., "theaters": ...} for the film's
        opening weekend (the "Weekend" #1 row, i.e. the first Fri-Sun of the run),
        or an empty dict when the tab cannot be read.
        """
        url = _release_weekend_tab_url(source_url)
        if not url:
            return {}
        try:
            html = self.http_client.get_text(url)
        except Exception:
            return {}
        return _parse_release_weekend_tab(html)

    def _domestic_opening_weekend_rank(self, row: dict[str, str]) -> str:
        """Look up the film's rank on the Box Office Mojo domestic weekend chart for
        its opening weekend (the first Fri-Sun on/after the release date).

        Box Office Mojo's weekend chart (/weekend/by-date/<sunday>/) lists every
        title that earned domestic money that weekend, ranked by weekend gross. We
        match the film to its row by its Box Office Mojo release id (rl#######) when
        the source URL is a release page, otherwise by normalized title. Returns the
        rank as a string (e.g. "3") or "" if it cannot be found.
        """
        release_date = _parse_iso_date(row.get("Release Date", ""))
        if release_date is None:
            return ""
        sunday = _opening_weekend_sunday(release_date)
        ranks = self._weekend_chart_ranks(sunday)
        if not ranks:
            return ""
        release_id = _release_id_from_url(row.get("Source URL", ""))
        if release_id and release_id in ranks["by_release"]:
            return ranks["by_release"][release_id]
        title_key = normalize_box_office_title(row.get("Title Name", ""))
        if title_key and title_key in ranks["by_title"]:
            return ranks["by_title"][title_key]
        return ""

    def _weekend_chart_ranks(self, sunday: date) -> dict[str, dict[str, str]]:
        """Fetch + parse a weekend chart once, cached by weekend-ending Sunday.

        Returns {"by_release": {release_id: rank}, "by_title": {title_key: rank}}.
        """
        cache_key = sunday.isoformat()
        cached = self._weekend_rank_cache.get(cache_key)
        if cached is not None:
            return cached
        url = urljoin(BOX_OFFICE_MOJO_WEEKEND_BY_DATE_URL, f"{cache_key}/")
        result: dict[str, dict[str, str]] = {"by_release": {}, "by_title": {}}
        try:
            html = self.http_client.get_text(url)
        except Exception:
            self._weekend_rank_cache[cache_key] = result
            return result
        result = _parse_weekend_chart_ranks(html)
        self._weekend_rank_cache[cache_key] = result
        return result


def _first_release_link(cell):
    for anchor in cell.find_all("a"):
        href = anchor.get("href", "")
        text = _clean_text(anchor.get_text(" ", strip=True))
        if "/release/" not in href:
            continue
        if not text:
            continue
        return anchor
    return None


def _fallback_title(cell) -> str:
    text = _clean_text(cell.get_text(" ", strip=True))
    text = re.split(r"\b(?:Action|Adventure|Animation|Biography|Comedy|Crime|Documentary|Drama|Family|Fantasy|History|Horror|Music|Mystery|Romance|Sci-Fi|Thriller|Western|With:)\b", text, maxsplit=1)[0]
    return _clean_text(text)


def _extract_calendar_genre(cell, title: str) -> str:
    text = _clean_text(cell.get_text(" ", strip=True))
    after_title = _clean_text(re.sub(rf"^{re.escape(title)}", "", text, flags=re.IGNORECASE))
    genre_text = re.split(r"\bWith:\b|\b\d+\s+hr\b|\bCast,\s*Crew", after_title, maxsplit=1)[0]
    return _clean_text(genre_text)


def _extract_running_time(text: str) -> str:
    match = re.search(r"\b\d+\s+hr(?:\s+\d+\s+min)?\b|\b\d+\s+min\b", text)
    return match.group(0) if match else ""


def _extract_cast_details(text: str) -> str:
    match = re.search(r"\bWith:\s*(.*?)(?:\b\d+\s+hr\b|\b\d+\s+min\b|Cast,\s*Crew|$)", _clean_text(text))
    return _clean_text(f"With: {match.group(1)}") if match else ""


def _extract_detail_value(soup: BeautifulSoup, label: str) -> str:
    node = soup.find(string=lambda value: bool(value and _clean_text(value) == label))
    if not node:
        return ""
    parent = node.parent
    container = parent.parent if parent else None
    text = _clean_text(container.get_text(" ", strip=True) if container else parent.get_text(" ", strip=True))
    text = re.sub(rf"^{re.escape(label)}\s*", "", text, flags=re.IGNORECASE)
    return _clean_text(text)


def _parse_title_lines(text: str) -> list[str]:
    titles: list[str] = []
    seen: set[str] = set()
    for raw_line in (text or "").splitlines():
        for part in raw_line.split(","):
            cleaned = _clean_text(part)
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                titles.append(cleaned)
    return titles


def _parse_money(text: str) -> str:
    match = re.search(r"\$[\d,]+(?:\.\d+)?", text or "")
    return match.group(0) if match else ""


def _parse_theaters(text: str) -> str:
    match = re.search(r"([\d,]+)\s*theaters?", text or "", flags=re.IGNORECASE)
    return match.group(1) if match else ""


def _parse_count(text: str) -> str:
    """Pull a bare integer (e.g. a theater count "754" or "3,450") from a chart
    cell that has no "theaters" label of its own."""
    match = re.search(r"[\d,]+", text or "")
    return match.group(0) if match else ""


def _release_weekend_tab_url(source_url: str) -> str:
    """Build the "/release/rl#######/weekend/" tab URL from any release URL."""
    match = re.search(r"/release/rl\d+", str(source_url or ""), flags=re.IGNORECASE)
    if not match:
        return ""
    # match.group(0) is a root-absolute path ("/release/rl...."), so urljoin against
    # any same-host URL yields "https://www.boxofficemojo.com/release/rl..../weekend/".
    return urljoin(BOX_OFFICE_MOJO_RELEASE_URL, match.group(0) + "/weekend/")


def _select_release_weekend_table(soup: BeautifulSoup):
    """Pick the Domestic Weekend table on a release page's weekend tab.

    That table carries Rank, Weekend and Theaters columns; match on those header
    labels so we do not pick up an unrelated table on the page.
    """
    for table in soup.find_all("table"):
        header_text = table.get_text(" ", strip=True).lower()
        if "rank" in header_text and "theaters" in header_text and "weekend" in header_text:
            return table
    return soup.select_one("table.mojo-body-table") or soup.find("table")


def _parse_release_weekend_tab(html: str) -> dict[str, str]:
    """Parse a release page's Domestic Weekend tab and return the opening weekend's
    Rank, Weekend gross and Theaters.

    The table's columns are Date, Rank, Weekend (gross), %± LW, Theaters, Change,
    Avg, To Date, Weekend (run number). We map columns by their header labels so a
    change in column order does not break extraction, and we return the row whose
    run-number is "1" (the opening weekend). If that column cannot be identified we
    fall back to the first data row, which Box Office Mojo lists oldest-first.
    """
    soup = BeautifulSoup(html, "html.parser")
    table = _select_release_weekend_table(soup)
    if table is None:
        return {}
    table_rows = table.find_all("tr")
    if not table_rows:
        return {}

    header_labels = [
        _clean_text(cell.get_text(" ", strip=True))
        for cell in table_rows[0].find_all(["th", "td"])
    ]

    def _first_index(name: str) -> int:
        for index, label in enumerate(header_labels):
            if label.lower() == name.lower():
                return index
        return -1

    def _last_index(name: str) -> int:
        found = -1
        for index, label in enumerate(header_labels):
            if label.lower() == name.lower():
                found = index
        return found

    rank_idx = _first_index("Rank")
    gross_idx = _first_index("Weekend")  # first "Weekend" header = weekend gross
    theaters_idx = _first_index("Theaters")
    run_idx = _last_index("Weekend")  # last "Weekend" header = run/weekend number
    if rank_idx == -1:
        return {}

    def _row_stats(cells) -> dict[str, str]:
        stats = {"rank": _clean_text(cells[rank_idx].get_text(" ", strip=True))}
        if 0 <= gross_idx < len(cells):
            stats["weekend_gross"] = _parse_money(cells[gross_idx].get_text(" ", strip=True))
        if 0 <= theaters_idx < len(cells):
            stats["theaters"] = _parse_count(cells[theaters_idx].get_text(" ", strip=True))
        return stats

    first_row_stats: dict[str, str] | None = None
    for table_row in table_rows[1:]:
        cells = table_row.find_all(["td", "th"])
        if len(cells) <= rank_idx:
            continue
        rank = _clean_text(cells[rank_idx].get_text(" ", strip=True))
        if not re.fullmatch(DIGITS_PATTERN, rank):
            continue
        if first_row_stats is None:
            first_row_stats = _row_stats(cells)
        # Prefer the opening weekend (run number "1") when we can read that column.
        if run_idx != -1 and run_idx != gross_idx and 0 <= run_idx < len(cells):
            run_number = _clean_text(cells[run_idx].get_text(" ", strip=True))
            if run_number == "1":
                return _row_stats(cells)
    return first_row_stats or {}


def _opening_weekend_sunday(release_date: date) -> date:
    """Return the Sunday that ends the film's opening weekend.

    Box Office Mojo reports the opening figure for the first Friday-Sunday weekend.
    For a Mon-Thu release the opening weekend is the upcoming Fri-Sun; for a Fri-Sun
    release it is that same weekend.
    """
    weekday = release_date.weekday()  # Mon=0 .. Sun=6
    if weekday <= 3:  # Mon-Thu -> the coming Friday
        friday = release_date + timedelta(days=(4 - weekday))
    elif weekday == 4:  # Friday
        friday = release_date
    else:  # Sat/Sun -> the Friday that started this weekend
        friday = release_date - timedelta(days=(weekday - 4))
    return friday + timedelta(days=2)


def _release_id_from_url(url: str) -> str:
    match = re.search(RELEASE_ID_PATTERN, str(url or ""), flags=re.IGNORECASE)
    return match.group(1).lower() if match else ""


def _parse_iso_date(value: str) -> date | None:
    cleaned = _clean_text(str(value or ""))
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError:
        return _try_parse_release_date(cleaned)


def normalize_box_office_title(value: str) -> str:
    text = _clean_text(str(value or "")).lower()
    return re.sub(NON_ALNUM_PATTERN, " ", text).strip()


def _parse_weekend_chart_ranks(html: str) -> dict[str, dict[str, str]]:
    """Parse a Box Office Mojo weekend chart into rank lookups.

    The weekend chart is a table whose first data column is the current-week rank and
    whose release column links to /release/rl#######. We build two maps from it:
    release id -> rank, and normalized title -> rank.
    """
    by_release: dict[str, str] = {}
    by_title: dict[str, str] = {}
    soup = BeautifulSoup(html, "html.parser")
    for table_row in soup.find_all("tr"):
        cells = table_row.find_all("td")
        if len(cells) < 2:
            continue
        rank = _clean_text(cells[0].get_text(" ", strip=True))
        if not re.fullmatch(DIGITS_PATTERN, rank):
            continue
        release_anchor = None
        for anchor in table_row.find_all("a"):
            if "/release/rl" in (anchor.get("href", "") or "").lower():
                release_anchor = anchor
                break
        if release_anchor is None:
            continue
        release_id = _release_id_from_url(release_anchor.get("href", ""))
        title_key = normalize_box_office_title(release_anchor.get_text(" ", strip=True))
        if release_id and release_id not in by_release:
            by_release[release_id] = rank
        if title_key and title_key not in by_title:
            by_title[title_key] = rank
    return {"by_release": by_release, "by_title": by_title}


def _domestic_release_url(soup: BeautifulSoup) -> str:
    for anchor in soup.find_all("a"):
        href = anchor.get("href", "") or ""
        if re.search(r"/release/rl\d+", href):
            return urljoin(BOX_OFFICE_MOJO_TITLE_URL, href.split("?")[0])
    return ""


def _extract_domestic_total(soup: BeautifulSoup) -> str:
    node = soup.find(string=lambda value: bool(value and _clean_text(value).startswith("Domestic")))
    if not node:
        return ""
    container = node.parent.parent if node.parent else None
    text = _clean_text(container.get_text(" ", strip=True)) if container else _clean_text(str(node))
    return _parse_money(text)


def _try_parse_release_date(value: str) -> date | None:
    value = _clean_text(value)
    if not re.search(r"\b20\d{2}\b", value):
        return None
    try:
        return date_parser.parse(value, fuzzy=True).date()
    except (TypeError, ValueError):
        return None


def _append_detail(existing: str, addition: str) -> str:
    return "; ".join(part for part in [existing, addition] if part)


_CHANGE_DATE_FORMATS = ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d")  # "Aug 21, 2026", "July 14, 2026"
_MONTH_DATE_PATTERN = re.compile(
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})",
    re.IGNORECASE,
)
_ARROW_TEXTS = {"", "→", "->", "=>", "»", "›", "⟶", "➔"}


def _change_cell_text(cell: Any) -> str:
    return " ".join(cell.get_text(" ", strip=True).split())


_MONTH_DAY_ONLY_PATTERN = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})\b(?!,?\s*\d{4})",
    re.IGNORECASE,
)


def _parse_change_date(text: str, reference: date | None = None) -> date | None:
    """Parse 'Dec 4, 2026', 'Fri Dec 4, 2026', 'Friday, December 4, 2026',
    'Sept 4, 2026' or '2026-12-04'. With ``reference`` (e.g. the posted date) a
    year-less 'Fri Dec 4' is also accepted, rolled into the next year when it
    would otherwise land well before the reference. 'New' / 'Removed' -> None."""
    text = (text or "").strip()
    if not text:
        return None
    for fmt in _CHANGE_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    match = _MONTH_DATE_PATTERN.search(text)
    if match:
        month = match.group(1)[:3].title()
        try:
            return datetime.strptime(f"{month} {match.group(2)} {match.group(3)}", "%b %d %Y").date()
        except ValueError:
            return None
    if reference is not None:
        match = _MONTH_DAY_ONLY_PATTERN.search(text)
        if match:
            month = match.group(1)[:3].title()
            try:
                guess = datetime.strptime(f"{month} {match.group(2)} {reference.year}", "%b %d %Y").date()
            except ValueError:
                return None
            if guess < reference - timedelta(days=180):
                guess = guess.replace(year=guess.year + 1)
            return guess
    return None


def _is_date_only(text: str) -> bool:
    """True when the text is just a date (optionally with a weekday)."""
    match = _MONTH_DATE_PATTERN.search(text or "")
    if not match:
        return False
    leftover = (text[: match.start()] + text[match.end():]).strip(" ,-")
    return len(leftover) <= 10  # room for a weekday name, nothing more


def _select_changes_table(soup: BeautifulSoup):
    """Pick the table that carries the Old Date / New Date change columns."""
    for table in soup.find_all("table"):
        header_text = table.get_text(" ", strip=True).lower()
        if "old date" in header_text and "new date" in header_text:
            return table
    return (
        soup.select_one("table.mojo-table-annotated")
        or soup.select_one("table.mojo-body-table")
        or soup.find("table")
    )


def _find_next_changes_href(soup: BeautifulSoup) -> str | None:
    """Return the href of the 'Next page' control, if one is present and active."""
    for anchor in soup.find_all("a"):
        label = anchor.get_text(" ", strip=True).lower()
        if label.startswith("next"):
            href = anchor.get("href")
            if href:
                return href
    return None


def _change_data_cells(table_row: Any) -> list[Any]:
    """The row's real columns: decorative arrow/shim cells removed."""
    cells = []
    for cell in table_row.find_all(["td", "th"], recursive=False) or table_row.find_all(["td", "th"]):
        classes = " ".join(cell.get("class") or [])
        if "shim" in classes:
            continue
        if _change_cell_text(cell) in _ARROW_TEXTS and cells and len(cells) >= 4:
            # the arrow between Old Date and New Date
            continue
        cells.append(cell)
    return cells


def _parse_changes_page(
    html: str,
    initial_posted: date | None = None,
) -> tuple[list[dict[str, Any]], date | None, str | None]:
    """Parse one Box Office Mojo Changes page.

    Returns (rows, oldest_posted_date_on_page, next_page_href). Each row carries a
    ``_posted`` ``date`` (the change's published date, taken from the date header
    it sits under) plus the display columns.

    The parser walks every table row and heading on the page in document order, so
    it works whether the posted-date headers are rows inside one table or headings
    between per-day tables. ``initial_posted`` is the posted date of the last
    change on the previous page, for a date group split across pages.
    """
    soup = BeautifulSoup(html, "html.parser")

    rows: list[dict[str, Any]] = []
    posted_dates: list[date] = []
    current_posted: date | None = initial_posted

    for element in soup.find_all(["tr", "h1", "h2", "h3", "h4", "h5", "h6", "caption"]):
        if element.name != "tr":
            text = _change_cell_text(element)
            if _is_date_only(text):
                current_posted = _parse_change_date(text) or current_posted
            continue

        cells = element.find_all(["td", "th"])
        if not cells:
            continue
        texts = [_change_cell_text(cell) for cell in cells]
        joined = " ".join(texts).lower()
        nonempty = [text for text in texts if text and text not in _ARROW_TEXTS]

        # Column-header row -> skip.
        if "old date" in joined and "new date" in joined:
            continue
        # Posted-date group header (one date, maybe spread over a colspan cell).
        if len(nonempty) == 1 and _is_date_only(nonempty[0]):
            current_posted = _parse_change_date(nonempty[0]) or current_posted
            continue

        parsed = _parse_change_row(element, current_posted)
        if parsed is None or current_posted is None:
            continue
        release, distributor, scale, old_date, new_date = parsed

        posted_dates.append(current_posted)
        rows.append(
            {
                "_posted": current_posted,
                "Release": release,
                "Distributor": distributor,
                "Scale": scale,
                "Old Date": old_date,
                "New Date": new_date,
                "Change Posted": current_posted.isoformat(),
            }
        )

    oldest = min(posted_dates) if posted_dates else None
    return rows, oldest, _find_next_changes_href(soup)


_SCALE_WORDS = ("wide", "limited", "expands", "imax", "platform", "select")


def _date_like(text: str, reference: date | None) -> bool:
    lowered = (text or "").strip().lower()
    return lowered in ("new", "removed", "tba", "tbd") or _parse_change_date(text, reference) is not None


def _parse_change_row(table_row: Any, posted: date | None) -> tuple[str, str, str, str, str] | None:
    """Pull (release, distributor, scale, old date, new date) out of one change row.

    Works from the content rather than fixed positions: the old and new dates are
    the last two date-like cells (a date in any common form, 'New' or
    'Removed'); the release is the first cell (or the cell holding the title
    link); distributor and scale are the cells in between.
    """
    cells = [
        cell for cell in _change_data_cells(table_row)
        if _change_cell_text(cell) not in _ARROW_TEXTS
    ]
    if len(cells) < 3:
        return None
    texts = [_change_cell_text(cell) for cell in cells]
    date_indexes = [i for i, text in enumerate(texts) if i > 0 and _date_like(text, posted)]
    if len(date_indexes) < 2:
        return None
    old_index, new_index = date_indexes[-2], date_indexes[-1]
    old_date, new_date = texts[old_index], texts[new_index]
    if old_date.lower() == "removed" or new_date.lower() == "new":
        return None  # not an old -> new pair

    release_index = 0
    for i, cell in enumerate(cells[:old_index]):
        if cell.find("a", href=re.compile("/(release|title)/")):
            release_index = i
            break
    middle = [t for t in texts[release_index + 1:old_index] if t]
    release = texts[release_index]
    # extra text cells right after the title (e.g. "2026 Re-release") belong to it
    while len(middle) > 2:
        release = f"{release} {middle.pop(0)}"
    distributor, scale = "", ""
    if len(middle) == 2:
        distributor, scale = middle
    elif len(middle) == 1:
        if any(word in middle[0].lower() for word in _SCALE_WORDS):
            scale = middle[0]
        else:
            distributor = middle[0]
    if not release:
        return None
    return release, distributor, scale, old_date, new_date


def _find_prerelease_href(soup: BeautifulSoup) -> str | None:
    """Link to Box Office Mojo's 'Pre-release titles' view of the Changes page."""
    for anchor in soup.find_all("a"):
        label = anchor.get_text(" ", strip=True).lower()
        href = anchor.get("href") or ""
        if "pre-release" in label or "prerelease" in label.replace("-", "") or "prerelease" in href.lower():
            if href and "changes" in href.lower():
                return href
    return None


def _describe_unparsed_page(html: str) -> str:
    """Short diagnostic for a Changes page that yielded no rows."""
    soup = BeautifulSoup(html or "", "html.parser")
    title = _change_cell_text(soup.title) if soup.title else "(no title)"
    lowered = (html or "").lower()
    blocked = any(marker in lowered for marker in ("captcha", "robot check", "automated access", "not a robot"))
    hint = (
        "Box Office Mojo appears to be serving a bot-check page to this server instead of the data."
        if blocked
        else "The page layout may have changed."
    )
    return (
        f"Box Office Mojo's Schedule Changes page returned no readable changes "
        f"(page title: '{title[:80]}', {len(html or '')} bytes, "
        f"{len(soup.find_all('table'))} tables, {len(soup.find_all('tr'))} rows). {hint}"
    )


def _change_match_reason(row: dict[str, Any], window_start: date, window_end: date) -> str:
    """Why a change belongs in the window ('' when it doesn't)."""
    reasons: list[str] = []
    posted = row.get("_posted")
    if isinstance(posted, date) and window_start <= posted <= window_end:
        reasons.append("Posted in range")
    reference = posted if isinstance(posted, date) else None
    release_dates = [
        _parse_change_date(str(row.get("Old Date", "") or ""), reference),
        _parse_change_date(str(row.get("New Date", "") or ""), reference),
    ]
    if any(value and window_start <= value <= window_end for value in release_dates):
        reasons.append("Release date in range")
    return " + ".join(reasons)


def _release_date_change_rows(
    current_snapshot: dict[str, Any],
    previous_snapshots: list[dict[str, Any]],
) -> list[dict[str, str]]:
    return _release_date_change_rows_for_rows(_boxoffice_rows(current_snapshot), previous_snapshots)


def _release_date_change_rows_for_rows(
    current_rows: list[dict[str, Any]],
    previous_snapshots: list[dict[str, Any]],
) -> list[dict[str, str]]:
    previous_by_key = _previous_release_dates_by_key(previous_snapshots)
    changes: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for current_row in current_rows:
        key = _release_identity(current_row)
        if not key:
            continue
        new_date = _clean_text(str(current_row.get("Release Date", "") or ""))
        if not new_date:
            continue
        # match by Box Office Mojo release id first; fall back to the title
        # key so a Limited run and its later Wide expansion (which BOM may
        # list under a different release id) still line up
        previous_entries = previous_by_key.get(key) or previous_by_key.get(_title_key(current_row), [])
        if not previous_entries:
            continue
        new_scale = _clean_text(str(current_row.get("Scale", "") or ""))
        date_entry = next((item for item in previous_entries if item["release_date"] != new_date), None)
        old_date = date_entry["release_date"] if date_entry else ""

        # Limited -> Wide expansion: the movie previously appeared as Limited
        # and is now scheduled as Wide (with the updated release date)
        limited_entry = None
        if "wide" in new_scale.lower():
            limited_entry = next(
                (item for item in previous_entries
                 if "limited" in str(item.get("scale", "")).lower()),
                None,
            )
        if not old_date and not limited_entry:
            continue
        if limited_entry and limited_entry["release_date"] != new_date:
            # prefer the Limited run's date as the "old" date for expansions
            old_date = limited_entry["release_date"]
        old_scale = str((limited_entry or date_entry or {}).get("scale", "") or "")

        change_parts = []
        if old_date and old_date != new_date:
            change_parts.append("Date change")
        if limited_entry:
            change_parts.append("Limited → Wide expansion")
        change_type = " + ".join(change_parts)

        display_old_date = old_date or new_date
        title = _clean_text(str(current_row.get("Title Name", "") or ""))
        change_key = (key, display_old_date, new_date, change_type)
        if change_key in seen:
            continue
        seen.add(change_key)
        changes.append(
            {
                "Title Name": title,
                "Old Release Date": display_old_date,
                "New Release Date": new_date,
                "Release Date Change": _release_date_change_label(display_old_date, new_date),
                "Old Scale": old_scale,
                "New Scale": new_scale,
                "Change Type": change_type,
            }
        )
    changes.sort(key=lambda item: (item["New Release Date"], item["Title Name"].lower()))
    return changes


def _release_date_change_label(old_date: str, new_date: str) -> str:
    try:
        old = date.fromisoformat(old_date)
        new = date.fromisoformat(new_date)
    except ValueError:
        return ""
    day_delta = (new - old).days
    if day_delta == 0:
        return "No change"
    direction = "later" if day_delta > 0 else "earlier"
    days = abs(day_delta)
    unit = "day" if days == 1 else "days"
    return f"Moved {direction} by {days} {unit}"


def _previous_release_dates_by_key(previous_snapshots: list[dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    previous_by_key: dict[str, list[dict[str, str]]] = {}
    for snapshot in previous_snapshots:
        run_id = str(snapshot.get("run_id", "") or "")
        created_at = str(snapshot.get("created_at", "") or "")
        for row in _boxoffice_rows(snapshot):
            key = _release_identity(row)
            release_date = _clean_text(str(row.get("Release Date", "") or ""))
            if not key or not release_date:
                continue
            entry = {
                "release_date": release_date,
                "scale": _clean_text(str(row.get("Scale", "") or "")),
                "run_id": run_id,
                "created_at": created_at,
            }
            # index under the release-id key AND the title key, so a Wide
            # expansion listed under a new BOM release id still matches the
            # earlier Limited run of the same movie
            for index_key in {key, _title_key(row)} - {""}:
                previous_by_key.setdefault(index_key, []).append(entry)
    return previous_by_key


def _boxoffice_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in snapshot.get("boxoffice_schedule_rows", []):
        if isinstance(row, dict):
            rows.append(row)
    for section in snapshot.get("sections", []):
        if not isinstance(section, dict):
            continue
        if section.get("key") != "boxoffice":
            continue
        for row in section.get("rows", []):
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _release_identity(row: dict[str, Any]) -> str:
    source_url = str(row.get("Source URL", "") or "")
    if source_url:
        path = urlsplit(source_url).path.rstrip("/").lower()
        if "/release/" in path:
            return path
    return _title_key(row)


def _title_key(row: dict[str, Any]) -> str:
    title = _clean_text(str(row.get("Title Name", "") or "")).lower()
    return re.sub(r"[^a-z0-9]+", " ", title).strip()


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def _dedupe_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str]] = set()
    output: list[dict[str, str]] = []
    for row in rows:
        key = (row.get("Title Name", "").lower(), row.get("Release Date", ""))
        if key in seen:
            continue
        seen.add(key)
        output.append(row)
    return output
