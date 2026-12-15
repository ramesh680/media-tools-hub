"""Memory guards for the 512 MB Render free instance (Render 'exceeded its memory limit' restarts)."""
from io import BytesIO
import asyncio

from openpyxl import load_workbook

from app.models import ExportPayload
from app.services.cache import TTLCache
from app.services.exporting import ExportService


def test_ttl_cache_drops_oldest_beyond_max_entries():
    cache = TTLCache(3600, max_entries=2)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    assert cache.get("a") is None and cache.get("b") == 2 and cache.get("c") == 3


def _snapshot(run_id=7):
    rows = [{"Title": f"T{i}", "Year": "2026"} for i in range(5)]
    return {"run_id": run_id, "tracker_type": "indian_release_tracker", "title": "x",
            "sections": [{"key": "all_titles", "title": "All", "columns": ["Title", "Year"], "rows": rows}]}


def test_history_backed_exports_hold_no_rows_and_are_reused():
    loads = []
    svc = ExportService(3600, max_entries=10, run_loader=lambda rid: loads.append(rid) or _snapshot(rid))
    first = svc.register_snapshot_exports(_snapshot())["sections"][0]["export_id"]
    again = svc.register_snapshot_exports(_snapshot())["sections"][0]["export_id"]
    assert first == again                                  # re-opening a run doesn't add another copy
    assert svc.cache.get(first).rows == []                 # rows stay in SQLite until a download
    resp = svc.render_export(first, "csv")
    assert resp.status_code == 200 and loads == [7]


def test_xlsx_export_is_streamed_with_header_and_widths():
    svc = ExportService(3600)
    payload = ExportPayload("All", ["Title", "Year"], [{"Title": "A long title name", "Year": "2026"}], "x", "all")
    resp = svc._xlsx_response(payload)
    async def body():
        return b"".join([chunk async for chunk in resp.body_iterator])
    ws = load_workbook(BytesIO(asyncio.run(body()))).active
    assert [c.value for c in ws[1]] == ["Title", "Year"] and ws["A1"].font.b
    assert ws["A2"].value == "A long title name" and ws.freeze_panes == "A2"
