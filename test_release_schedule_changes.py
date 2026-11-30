"""Release Schedule Changes: changes posted before the window still show up when
their release date is in the window (the Elsinore Dec 20 -> Dec 4 case), and a
date group split across pages keeps its posted date."""
from datetime import date

from app.services.box_office_mojo import BoxOfficeMojoService, _parse_changes_page


def _row(title, dist, scale, old, new):
    return (
        f"<tr><td><a href='/release/rl1/'>{title}</a></td><td>{dist}</td><td>{scale}</td>"
        f"<td>{old}</td><td class='mojo-field-type-shim'>&rarr;</td><td>{new}</td></tr>"
    )


def _header(text):
    return f"<tr class='mojo-annotation-row'><th colspan='6'>{text}</th></tr>"


def _page(body, next_href=None):
    nav = f"<a href='{next_href}'>Next page &rarr;</a>" if next_href else ""
    return (
        "<html><body>" + nav + "<table><tr><th>Release</th><th>Distributor</th><th>Scale</th>"
        "<th>Old Date</th><th></th><th>New Date</th></tr>" + body + "</table></body></html>"
    )


PAGE1 = _page(
    _header("November 28, 2026")
    + _row("Some Recent Film", "Neon", "Wide", "Jan 9, 2027", "Feb 6, 2027")
    + _header("November 12, 2026")
    + _row("Old Unrelated Film", "A24", "Wide", "Mar 5, 2027", "Apr 2, 2027"),
    next_href="/calendar/changes/?offset=30",
)
# Page 2 continues the "November 12" group with no header of its own.
PAGE2 = _page(
    _row("Elsinore", "Focus Features", "Wide", "Dec 20, 2026", "Dec 4, 2026")
    + _header("August 1, 2026")
    + _row("Ancient Change", "Lionsgate", "Wide", "Dec 1, 2026", "Dec 2, 2026")
)


class FakeHttp:
    def __init__(self):
        self.calls = []

    def get_text(self, url):
        self.calls.append(url)
        return PAGE2 if "offset=30" in url else PAGE1


def test_split_group_keeps_posted_date():
    rows, _, _ = _parse_changes_page(PAGE2, initial_posted=date(2026, 11, 12))
    assert rows[0]["Release"] == "Elsinore"
    assert rows[0]["Change Posted"] == "2026-11-12"


def test_change_posted_earlier_is_found_by_release_date():
    service = BoxOfficeMojoService(FakeHttp())
    result = service.fetch_release_schedule_changes(
        today=date(2026, 11, 30),
        start_date=date(2026, 11, 23),   # app default: last 7 days ...
        end_date=date(2026, 12, 30),     # ... through next 30 days
    )
    rows = {r["Release"]: r for r in result["sections"][0]["rows"]}
    assert "Elsinore" in rows, rows
    assert rows["Elsinore"]["Old Date"] == "Dec 20, 2026"
    assert rows["Elsinore"]["New Date"] == "Dec 4, 2026"
    assert rows["Elsinore"]["Matched On"] == "Release date in range"
    assert rows["Some Recent Film"]["Matched On"] == "Posted in range"
    assert "Old Unrelated Film" not in rows
    # posted before the 60-day scan floor -> not reported
    assert "Ancient Change" not in rows


if __name__ == "__main__":
    test_split_group_keeps_posted_date()
    test_change_posted_earlier_is_found_by_release_date()
    print("ok")


# --- layout variants ---------------------------------------------------------

def test_date_headings_between_tables_and_weekday_dates():
    html = (
        "<html><body><h3>Saturday, November 28, 2026</h3><table>"
        "<tr><th>Release</th><th>Distributor</th><th>Scale</th><th>Old Date</th><th></th><th>New Date</th></tr>"
        "<tr><td>Elsinore</td><td>Focus Features</td><td>Wide</td><td>Dec 20, 2026</td><td>&rarr;</td><td>Dec 4, 2026</td></tr>"
        "</table><h3>Sept 3, 2026</h3><table>"
        "<tr><td>Other</td><td>Neon</td><td>Limited</td><td>New</td><td>&rarr;</td><td>Removed</td></tr>"
        "</table></body></html>"
    )
    rows, oldest, _ = _parse_changes_page(html)
    assert [r["Release"] for r in rows] == ["Elsinore", "Other"]
    assert rows[0]["Old Date"] == "Dec 20, 2026" and rows[0]["New Date"] == "Dec 4, 2026"
    assert rows[0]["Change Posted"] == "2026-11-28"
    assert oldest == date(2026, 9, 3)


def test_release_with_subtitle_cell_and_no_shim_class():
    html = _page(
        _header("November 20, 2026")
        + "<tr><td>Wicked</td><td>2026 Re-release</td><td>Universal</td><td>Wide</td>"
          "<td>Dec 1, 2026</td><td>&rarr;</td><td>Dec 8, 2026</td></tr>"
    )
    rows, _, _ = _parse_changes_page(html)
    assert rows[0]["Release"] == "Wicked 2026 Re-release"
    assert rows[0]["Distributor"] == "Universal" and rows[0]["Scale"] == "Wide"
    assert rows[0]["New Date"] == "Dec 8, 2026"


def test_block_page_raises_instead_of_empty_result():
    class Blocked:
        def get_text(self, url):
            return "<html><head><title>Robot Check</title></head><body>Enter the characters (captcha)</body></html>"

    import pytest
    with pytest.raises(RuntimeError, match="bot-check"):
        BoxOfficeMojoService(Blocked()).fetch_release_schedule_changes(
            today=date(2026, 11, 30), start_date=date(2026, 11, 1), end_date=date(2026, 12, 31)
        )


def test_empty_match_shows_reference_rows_and_scan_note():
    service = BoxOfficeMojoService(FakeHttp())
    result = service.fetch_release_schedule_changes(
        today=date(2026, 11, 30), start_date=date(2027, 6, 1), end_date=date(2027, 6, 30)
    )
    assert result["sections"][0]["row_count"] == 0
    reference = result["sections"][1]
    assert reference["key"] == "release_schedule_changes_reference"
    assert reference["rows"][0]["Release"] == "Some Recent Film"
    assert "Scanned" in result["summary"] and "posted 2026-" in result["summary"]


# --- weekday dates, year-less dates, Pre-release view --------------------------

def test_weekday_and_yearless_dates_are_parsed():
    html = _page(
        _header("Tuesday, November 17, 2026")
        + _row("Elsinore", "Focus Features", "Wide", "Sun Dec 20, 2026", "Fri Dec 4, 2026")
        + _row("No Year Film", "Neon", "Limited", "Fri Jan 8", "Fri Feb 5")
        + _row("Love of Your Life", "Amazon Studios", "Wide", "Wed Oct 14, 2026", "Removed")
    )
    rows, _, _ = _parse_changes_page(html)
    names = [r["Release"] for r in rows]
    assert names == ["Elsinore", "No Year Film", "Love of Your Life"], names
    assert rows[0]["New Date"] == "Fri Dec 4, 2026"
    assert rows[0]["Distributor"] == "Focus Features" and rows[0]["Scale"] == "Wide"


def test_prerelease_view_is_also_scanned():
    default_page = (
        "<html><body><a href='/calendar/changes/?prerelease=true'>Pre-release titles</a>"
        + _page(_header("October 13, 2026")
                + _row("Love of Your Life", "Amazon Studios", "Wide", "Wed Oct 14, 2026", "Removed"))[12:]
    )
    prerelease_page = _page(
        _header("November 17, 2026")
        + _row("Elsinore", "Focus Features", "Wide", "Sun Dec 20, 2026", "Fri Dec 4, 2026")
    )

    class Http:
        def get_text(self, url):
            return prerelease_page if "prerelease" in url else default_page

    result = BoxOfficeMojoService(Http()).fetch_release_schedule_changes(
        today=date(2026, 11, 30), start_date=date(2026, 11, 1), end_date=date(2026, 12, 31)
    )
    rows = {r["Release"]: r for r in result["sections"][0]["rows"]}
    assert "Elsinore" in rows
    assert rows["Elsinore"]["Matched On"] == "Posted in range + Release date in range"
