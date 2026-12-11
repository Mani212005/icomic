"""Parallel page work behind the assemble-pdf endpoint keeps the serial output and errors."""

import hashlib
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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

AI_ROOT = Path(__file__).parents[2]
FIXTURES = AI_ROOT / "tests/fixtures/lettering"
LETTERING = ("speech-tail", "narration", "thought", "unicode-latin", "unicode-devanagari")
PRESETS = ("print", "print-plus", "print-heavy")
FORMATS = ("PNG", "JPEG", "WEBP")
# A stuck pool would block an export forever; every scenario here finishes in seconds.
SCENARIO_TIMEOUT_S = 300
HANG_TIMEOUT_S = 15
STOP_GRACE_S = 10
RUN_SCENARIO = (
    "import sys; from tests.contract import test_parallel_export_http as scenarios; "
    "getattr(scenarios, sys.argv[1])(*sys.argv[2:])"
)


def _stop_session(process):
    """Stop the scenario's session; the resource tracker ignores SIGTERM and unlinks semaphores."""
    os.killpg(process.pid, signal.SIGTERM)
    deadline = time.monotonic() + STOP_GRACE_S
    while time.monotonic() < deadline:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    return False


def _run_bounded(scenario, *args, timeout=SCENARIO_TIMEOUT_S):
    """Run a scenario in its own session so a hang fails the test and stops every worker."""
    path = os.pathsep.join(filter(None, [str(AI_ROOT), os.environ.get("PYTHONPATH")]))
    process = subprocess.Popen(
        [sys.executable, "-c", RUN_SCENARIO, scenario, *args],
        cwd=AI_ROOT,
        env={**os.environ, "PYTHONPATH": path},
        start_new_session=True,
    )
    try:
        returncode = process.wait(timeout)
    except subprocess.TimeoutExpired:
        stopped = _stop_session(process)
        pytest.fail(
            f"{scenario} did not finish within {timeout} s; "
            + ("its processes stopped" if stopped else "its processes survived SIGTERM")
        )
    if returncode != 0:
        pytest.fail(f"{scenario} exited with {returncode}; see the captured output")


def _lettering(name):
    doc = LetteringDocument.model_validate_json((FIXTURES / f"{name}.input.json").read_bytes())
    return {
        "version": "page-lettering-v1",
        "input": doc.model_dump(mode="json"),
        "overrides": {},
        "zone_overrides": {},
        "layout": layout_page(doc).model_dump(mode="json"),
    }


@contextmanager
def _server():
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 11, 12, tzinfo=tz)

    futures = []

    class ObservedPool(export_workers.ProcessPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            futures.append(future)
            return future

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(pdf_module, "datetime", FixedDateTime)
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
        yield monkeypatch, TestClient(app), storage, futures, finishes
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
    response = client.post("/internal/v1/assemble-pdf", json=payload)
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


def print_pdf_matches_serial():
    with _server() as (monkeypatch, client, storage, futures, finishes):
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


def corrupt_page_returns_serial_error(export_format):
    with _server() as (monkeypatch, client, storage, futures, _):
        pages = _pages(storage, corrupt_page=2)

        expected = _serial(monkeypatch, lambda: _export(client, pages, export_format))
        assert not futures
        assert expected[0] >= 400

        assert _export(client, pages, export_format) == expected
        assert futures and isinstance(futures[1].exception(), OSError)


def concurrent_exports_match_serial():
    with _server() as (monkeypatch, client, storage, futures, _):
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


def _hang(*_):
    Path(os.environ["EXPORT_HANG_MARKERS"], str(os.getpid())).touch()
    threading.Event().wait()


def hung_export(markers):
    with _server() as (monkeypatch, client, storage, _, _):
        monkeypatch.setenv("EXPORT_HANG_MARKERS", markers)
        monkeypatch.setattr(pdf_module, "_finish_page", _hang)
        _export(client, _pages(storage), "pdf")


def test_thirteen_page_print_pdf_and_finish_derivatives_match_serial_bytes():
    _run_bounded("print_pdf_matches_serial")


@pytest.mark.parametrize("export_format", ["pdf", "png_zip"])
def test_corrupt_page_in_parallel_export_returns_the_serial_error(export_format):
    _run_bounded("corrupt_page_returns_serial_error", export_format)


def test_concurrent_zip_and_pdf_exports_on_one_server_return_serial_bytes():
    _run_bounded("concurrent_exports_match_serial")


def test_a_hung_export_worker_fails_at_the_deadline_and_is_stopped(tmp_path):
    started = time.monotonic()
    with pytest.raises(pytest.fail.Exception, match="did not finish .* its processes stopped$"):
        _run_bounded("hung_export", str(tmp_path), timeout=HANG_TIMEOUT_S)

    assert time.monotonic() - started < HANG_TIMEOUT_S + STOP_GRACE_S
    workers = [int(marker.name) for marker in tmp_path.iterdir()]
    assert workers
    for pid in workers:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
