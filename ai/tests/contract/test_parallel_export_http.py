"""Parallel page work behind the assemble-pdf endpoint keeps the serial output and errors."""

import hashlib
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.gen.models import LetteringDocument
from app.main import create_app
from app.services import export_workers
from app.services import pdf as pdf_module
from app.services.lettering import layout_page
from tests.image_fixtures import image_bytes

FIXTURES = Path(__file__).parents[1] / "fixtures/lettering"
LETTERING = ("speech-tail", "narration", "thought", "unicode-latin", "unicode-devanagari")
PRESETS = ("print", "print-plus", "print-heavy")
FORMATS = ("PNG", "JPEG", "WEBP")
# A stuck pool would block the request forever; every export here finishes in seconds.
REQUEST_TIMEOUT_S = 120


def _lettering(name):
    doc = LetteringDocument.model_validate_json((FIXTURES / f"{name}.input.json").read_bytes())
    return {
        "version": "page-lettering-v1",
        "input": doc.model_dump(mode="json"),
        "overrides": {},
        "zone_overrides": {},
        "layout": layout_page(doc).model_dump(mode="json"),
    }


@pytest.fixture
def server(monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 11, 12, tzinfo=tz)

    monkeypatch.setattr(pdf_module, "datetime", FixedDateTime)
    futures = []

    class ObservedPool(export_workers.ProcessPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            futures.append(future)
            return future

    monkeypatch.setattr(export_workers, "ProcessPoolExecutor", ObservedPool)
    monkeypatch.setattr(export_workers, "_available_cores", lambda: 4)
    app = create_app()
    storage = app.state.storage_adapter
    finishes = []
    put = storage.put

    def recording_put(key, data, content_type):
        if key.startswith("finishes/"):
            finishes.append((key, data, content_type))
        return put(key, data, content_type)

    monkeypatch.setattr(storage, "put", recording_put)
    yield app, storage, futures, finishes
    assert multiprocessing.active_children() == []


def _pages(storage, corrupt_page=None):
    """Thirteen pages: lettered overlay art in three formats, then baked PNG and JPEG pages."""
    pages = []
    for number in range(1, 14):
        image_format = FORMATS[number % 3] if number <= 10 else ("PNG", "PNG", "JPEG")[number - 11]
        art = image_bytes(f"page-{number}", image_format)
        if number == corrupt_page:
            art = art[:-20]
        url = storage.put(f"pages/{number}", art, f"image/{image_format.lower()}")
        item = {
            "page_id": f"page-{number}",
            "page_number": number,
            "image_url": url,
            "provenance_metadata": {"source_hash": hashlib.sha256(art).hexdigest()},
            "finish_preset": PRESETS[number % 3],
        }
        if number <= 10:
            item["lettering_mode"] = "overlay"
            item["lettering"] = _lettering(LETTERING[number % len(LETTERING)])
        elif number == 13:
            item["finish_preset_explicit"] = True
        pages.append(item)
    return pages


def _export(client, pages, export_format):
    payload = {
        "job_id": str(uuid4()),
        "hashed_user_id": "user-hash-abc",
        "project_id": "22222222-2222-2222-2222-222222222222",
        "title": "Thirteen Pages",
        "page_size": "A4",
        "include_ai_disclosure": True,
        "pages": pages,
        "format": export_format,
    }
    with ThreadPoolExecutor(1) as request:
        response = request.submit(client.post, "/internal/v1/assemble-pdf", json=payload).result(
            timeout=REQUEST_TIMEOUT_S
        )
    body = response.json()
    if response.status_code == 200:
        assert body.pop("job_id") == payload["job_id"]
    return response.status_code, body


def _serial(monkeypatch, export):
    with monkeypatch.context() as serial:
        serial.setattr(export_workers, "_available_cores", lambda: 1)
        return export()


def _artifact(storage, body):
    url = body.pop("pdf_url")
    return storage.get(url), body


def test_thirteen_page_print_pdf_and_finish_derivatives_match_serial_bytes(server, monkeypatch):
    app, storage, futures, finishes = server
    client = TestClient(app)
    pages = _pages(storage)

    def export():
        status, body = _export(client, pages, "pdf")
        assert status == 200, body
        recorded = list(finishes)
        finishes.clear()
        return _artifact(storage, body), recorded

    expected = _serial(monkeypatch, export)
    assert not futures
    (_, body), derivatives = expected
    assert body["page_count"] == 14 and body["provenance_metadata_preserved"] is True
    assert [key.split("/")[1] for key, _, _ in derivatives] == [
        f"page-{number}" for number in (*range(1, 11), 13)
    ]

    assert export() == expected
    assert len(futures) == 11
    assert all(future.exception() is None for future in futures)


@pytest.mark.parametrize("export_format", ["pdf", "png_zip"])
def test_corrupt_page_in_parallel_export_returns_the_serial_error(
    export_format, server, monkeypatch
):
    app, storage, futures, _ = server
    client = TestClient(app)
    pages = _pages(storage, corrupt_page=2)

    expected = _serial(monkeypatch, lambda: _export(client, pages, export_format))
    assert not futures
    assert expected[0] >= 400

    assert _export(client, pages, export_format) == expected
    assert futures and isinstance(futures[1].exception(), OSError)


def test_concurrent_zip_and_pdf_exports_on_one_server_return_serial_bytes(server, monkeypatch):
    app, storage, futures, _ = server
    client = TestClient(app)
    pages = _pages(storage)

    def export(export_format):
        status, body = _export(client, pages, export_format)
        assert status == 200, body
        return _artifact(storage, body)

    expected = _serial(monkeypatch, lambda: {f: export(f) for f in ("pdf", "png_zip")})
    assert not futures

    formats = ["pdf", "png_zip"] * 3
    with ThreadPoolExecutor(len(formats)) as requests:
        results = list(requests.map(export, formats))

    assert results == [expected[f] for f in formats]
    # Ten lettered pages and the baked JPEG are pool jobs in both formats.
    assert len(futures) == 3 * (11 + 11)
    assert all(future.exception() is None for future in futures)
