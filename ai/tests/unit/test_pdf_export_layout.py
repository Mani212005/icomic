"""Page-art layout regression tests for PDF export."""

import json
import re
import subprocess
import zipfile
import zlib
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from app.adapters.storage.fake import FakeStorageAdapter
from app.gen.models import PageExportItem
from app.services.pdf import ExportIncompleteError, PdfAssemblyService, PdfWriter, parse_png_to_rgb
from tests.image_fixtures import placeholder_png


@pytest.mark.parametrize("page_size", ["A4", "US_Letter", "Custom_Comic"])
@pytest.mark.parametrize("image_size", [(400, 800), (800, 400)])
def test_page_art_uses_available_area_without_distortion(page_size, image_size):
    width, height = image_size
    image = placeholder_png(width, height)
    pdf = PdfWriter(page_size).build_pdf(
        project_id="layout-test",
        title="Layout",
        include_ai_disclosure=False,
        pages_data=[{"image_bytes": image, "page_number": 1}],
    )
    content = pdf_text(pdf)
    matrix = re.search(r"([\d.]+) 0 0 ([\d.]+) ([\d.]+) ([\d.]+) cm /Im1 Do", content)
    assert matrix, "page image transform is present"
    display_w, display_h = float(matrix[1]), float(matrix[2])
    assert display_w / display_h == pytest.approx(width / height, rel=0.002)
    page_w, page_h = PdfWriter.PAGE_DIMENSIONS[page_size]
    if height > width:
        assert display_h > page_h * 0.75
    else:
        assert display_w > page_w * 0.80


def test_empty_dialogue_does_not_emit_placeholder_section():
    pdf = PdfWriter().build_pdf(
        project_id="empty-dialogue",
        title="No filler",
        include_ai_disclosure=False,
        pages_data=[{"image_bytes": placeholder_png(), "page_number": 1}],
    )
    content = pdf_text(pdf)
    assert "PANEL SCRIPT & DIALOGUE" not in content
    assert "Visual storytelling panel - dialogue integrated in artwork." not in content


@pytest.mark.parametrize("page_size", ["A4", "US_Letter", "Custom_Comic"])
def test_cover_ink_curve_keeps_its_geometry_and_theme_color(page_size):
    pdf = PdfWriter(page_size).build_pdf(
        project_id="brand-layout",
        title="Brand fixture",
        include_ai_disclosure=False,
        pages_data=[{"image_bytes": placeholder_png(32, 48), "page_number": 1}],
    )
    curve = re.search(
        r"([\d.]+) ([\d.]+) ([\d.]+) RG 2\.5 w 1 J\s+"
        r"([\d.]+) ([\d.]+) m ([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+) c S",
        pdf_text(pdf),
    )
    assert curve, "Drawing Ink cover mark must remain a rounded vector stroke"
    *color, x0, y0, x1, y1, x2, y2, x3, y3 = map(float, curve.groups())
    theme = Path(__file__).parents[3] / "frontend/src/lib/design/theme.css"
    primary = re.search(r"--brand-primary:\s*#([0-9a-f]{6})", theme.read_text(), re.IGNORECASE)
    assert primary
    assert color == pytest.approx(
        [channel / 255 for channel in bytes.fromhex(primary[1])], abs=0.005
    )
    _, height = PdfWriter.PAGE_DIMENSIONS[page_size]
    assert [x0, height - y0, x1, height - y1, x2, height - y2, x3, height - y3] == pytest.approx(
        [31, 67.1, 27, 69.4, 22.5, 70.8, 17, 71.3], abs=0.01
    )


@pytest.mark.parametrize("page_size", ["A4", "US_Letter", "Custom_Comic"])
def test_long_cover_title_wraps_before_cover_details(page_size):
    title = "The Extraordinary Adventures of the Clockwork Cartographer Across Seven Kingdoms"
    pdf = PdfWriter(page_size).build_pdf(
        project_id="long-title",
        title=title,
        include_ai_disclosure=True,
        pages_data=[{"image_bytes": placeholder_png(), "page_number": 1}],
    )
    content = pdf_text(pdf)
    title_lines = re.findall(
        r"BT /F2 26 Tf 0\.1 0\.1 0\.15 rg\s+50 [\d.]+ Td \((.*?)\) Tj ET", content
    )
    assert len(title_lines) >= 2
    assert " ".join(title_lines) == title
    assert max(map(len, title_lines)) <= max(
        18, int((PdfWriter.PAGE_DIMENSIONS[page_size][0] - 100) / 14)
    )
    assert "MANDATORY AI-GENERATION DISCLOSURE" in content
    assert "PROJECT & PROVENANCE RECORD" in content


def test_export_keeps_rgb_master_pixels_and_original_attachment_bytes():
    storage = FakeStorageAdapter()
    current_art = placeholder_png(24, 18)
    original_master = placeholder_png(12, 10) + b"raw-master-metadata"
    art_url = storage.put("pages/current.png", current_art, "image/png")
    master_url = storage.put("pages/master.png", original_master, "image/png")
    pdf_url, _, _, _ = PdfAssemblyService(storage).assemble_pdf(
        project_id="master-integrity",
        title="Master integrity",
        page_size="A4",
        include_ai_disclosure=True,
        pages=[
            PageExportItem(
                page_number=1,
                image_url=art_url,
                original_image_url=master_url,
            )
        ],
    )
    pdf = storage.get(pdf_url)
    offset = pdf.find(original_master)
    assert offset >= 0
    extracted_original = pdf[offset : offset + len(original_master)]
    assert sha256(extracted_original).digest() == sha256(original_master).digest()
    # Every page keeps its own provider file as well as the earlier master it was drawn from.
    assert current_art in pdf
    assert original_master in pdf


@pytest.mark.parametrize("source_state", ["verified", "modified", "missing", "legacy"])
def test_export_provenance_preserves_distinct_sources_and_reports_unverified_hashes(source_state):
    storage = FakeStorageAdapter()
    service = PdfAssemblyService(storage)
    working = placeholder_png(28, 40)
    source = placeholder_png(14, 20) + b"original fixture attachment"
    raw = source if source_state != "modified" else source + b"changed"
    working_url = storage.put("pages/working.png", working, "image/png")
    source_url = working_url.replace("working.png", "provider.png")
    if source_state != "missing":
        storage.put("pages/provider.png", raw, "image/png")
    provenance = (
        {}
        if source_state == "legacy"
        else {
            "source_hash": sha256(source).hexdigest(),
            "raw_image_url": source_url,
        }
    )
    pages = [PageExportItem(page_number=1, image_url=working_url, provenance_metadata=provenance)]
    pdf_args = ("fixture-project", "Provenance fixture", "A4", True, pages)
    zip_args = ("fixture-project", "Provenance fixture", True, pages)
    if source_state == "missing":
        for generate, args in (
            (service.assemble_pdf, pdf_args),
            (service.assemble_png_zip, zip_args),
        ):
            with pytest.raises(ExportIncompleteError, match="unmodified provider image"):
                generate(*args)
        return

    pdf_url, pdf_preserved, _, _ = service.assemble_pdf(*pdf_args)
    zip_url, zip_preserved, _, _ = service.assemble_png_zip(*zip_args)
    verified = source_state == "verified"
    assert pdf_preserved == zip_preserved == verified
    expected_raw = working if source_state == "legacy" else raw
    pdf = storage.get(pdf_url)
    assert expected_raw in pdf
    assert sha256(expected_raw).hexdigest().encode() in pdf
    with zipfile.ZipFile(BytesIO(storage.get(zip_url))) as archive:
        [page] = json.loads(archive.read("manifest.json"))["pages"]
        assert archive.read(page["source_file"]) == expected_raw
        assert page["source_sha256"] == sha256(expected_raw).hexdigest()
        assert page["source_verified"] == verified
        disclosure = archive.read("DISCLOSURE.txt")
        if verified:
            assert page["sha256"] != page["source_sha256"]
            assert b"does not verify C2PA signatures" in disclosure
        else:
            assert b"provenance is incomplete" in disclosure
            text = subprocess.run(
                ["pdftotext", "-", "-"], input=pdf, capture_output=True, check=True
            ).stdout
            assert b"provenance is incomplete" in b" ".join(text.split())


def test_overlay_pdf_finishes_display_image_and_keeps_raw_attachment():
    storage = FakeStorageAdapter()
    image = Image.new("RGB", (128, 192), (142, 98, 72))
    output = BytesIO()
    image.save(output, format="PNG")
    raw = output.getvalue()
    url = storage.put("pages/overlay.png", raw, "image/png")
    service = PdfAssemblyService(storage)
    finished_url, _, _, _ = service.assemble_pdf(
        project_id="finish-test",
        title="Finish test",
        page_size="A4",
        include_ai_disclosure=False,
        finish_preset="print-heavy",
        pages=[
            PageExportItem(
                page_id="stable-page-id",
                page_number=1,
                image_url=url,
                lettering_mode="overlay",
            )
        ],
    )
    finished_pdf = storage.get(finished_url)
    assert raw in finished_pdf
    derivatives = [
        key for key in storage._blobs if key.startswith("finishes/stable-page-id/print-heavy/")
    ]
    assert len(derivatives) == 1
    assert storage.get(derivatives[0])

    raw_pdf_url, _, _, _ = service.assemble_pdf(
        project_id="finish-test",
        title="Finish test",
        page_size="A4",
        include_ai_disclosure=False,
        finish_preset="off",
        pages=[
            PageExportItem(
                page_id="stable-page-id",
                page_number=1,
                image_url=url,
                lettering_mode="overlay",
            )
        ],
    )
    raw_pdf = storage.get(raw_pdf_url)
    assert finished_pdf != raw_pdf


def test_explicit_preset_can_finish_baked_art():
    storage = FakeStorageAdapter()
    image = Image.new("RGB", (128, 192), (142, 98, 72))
    output = BytesIO()
    image.save(output, format="PNG")
    raw = output.getvalue()
    url = storage.put("pages/baked.png", raw, "image/png")
    pdf_url, _, _, _ = PdfAssemblyService(storage).assemble_pdf(
        project_id="finish-test",
        title="Finish test",
        page_size="A4",
        include_ai_disclosure=False,
        finish_preset="print",
        finish_preset_explicit=True,
        pages=[PageExportItem(page_id="baked-page", page_number=1, image_url=url)],
    )
    pdf = storage.get(pdf_url)
    assert raw in pdf
    assert any(key.startswith("finishes/baked-page/print/") for key in storage._blobs)


def test_twelve_page_native_art_export_stays_under_25_mb():
    image = Image.new("RGB", (1280, 1920), "#edf0e8")
    for x in range(0, 1280, 32):
        for y in range(0, 1920, 48):
            image.paste(
                ((x * 3) % 256, (y * 2) % 256, ((x + y) // 4) % 256), (x, y, x + 32, y + 48)
            )
    encoded = BytesIO()
    image.save(encoded, "PNG", optimize=True)
    display = encoded.getvalue()
    original = b"\x89PNG\r\n\x1a\n" + b"raw-original-provenance"
    pages = [
        {
            "page_number": number,
            "image_bytes": display,
            "original_image_bytes": original,
        }
        for number in range(1, 13)
    ]
    pdf = PdfWriter().build_pdf("size-test", "Twelve Page Test", True, pages)
    assert len(pdf) < 25 * 1024 * 1024
    assert pdf.count(original) == 12
    assert len(re.findall(rb"/Type /Page /Parent", pdf)) == 13


def test_cover_uses_first_page_art_and_falls_back_without_an_image():
    cover_art = Path(__file__).parent.parent / "fixtures/pdf_export/comic-01.jpg"
    pdf = PdfWriter().build_pdf(
        "cover-art",
        "The Tide Clock",
        True,
        [{"page_number": 1, "image_bytes": cover_art.read_bytes()}],
    )
    assert b"/CoverIm" in pdf
    assert b"The Tide Clock" in pdf
    assert "MANDATORY AI-GENERATION DISCLOSURE" in pdf_text(pdf)
    assert "PROJECT & PROVENANCE RECORD" in pdf_text(pdf)

    fallback = PdfWriter().build_pdf("cover-no-art", "Short Title", True, [])
    assert "Artwork preview unavailable" in pdf_text(fallback)
    assert "Short Title" in pdf_text(fallback)
    assert "MANDATORY AI-GENERATION DISCLOSURE" in pdf_text(fallback)


def test_cover_and_every_comic_header_use_the_project_title():
    image = Path(__file__).parent.parent / "fixtures/pdf_export/comic-01.jpg"
    title = "The Tide Clock"
    pdf = PdfWriter().build_pdf(
        "title-consistency",
        title,
        True,
        [{"page_number": number, "image_bytes": image.read_bytes()} for number in range(1, 4)],
    )
    content = pdf_text(pdf)
    assert "(The Tide Clock) Tj" in content
    for number in range(1, 4):
        assert f"({title} - Page {number}) Tj" in content


def test_palette_png_renders_with_its_palette_colours():
    image = Image.new("P", (2, 1))
    image.putpalette([220, 30, 40, 20, 80, 210] + [0] * (768 - 6))
    image.putdata([0, 1])
    from io import BytesIO

    encoded = BytesIO()
    image.save(encoded, format="PNG")
    width, height, pixels = parse_png_to_rgb(encoded.getvalue())
    assert (width, height) == (2, 1)
    assert pixels == bytes((220, 30, 40, 20, 80, 210))


def test_long_page_heading_fits_comic_page_width():
    title = "The Extraordinary Adventures of the Clockwork Cartographer Across Seven Kingdoms"
    pdf = PdfWriter("Custom_Comic").build_pdf(
        project_id="long-page-heading",
        title=title,
        include_ai_disclosure=True,
        pages_data=[{"image_bytes": placeholder_png(), "page_number": 1}],
    )
    content = pdf_text(pdf)
    heading = re.search(
        r"BT /F2 ([\d.]+) Tf 0\.2 0\.2 0\.2 rg\s+50 [\d.]+ Td \((.*?)\) Tj ET",
        content,
    )
    assert heading
    font_size = float(heading[1])
    page_heading = heading[2]
    assert page_heading == f"{title} - Page 1"
    assert (
        font_size * len(page_heading) * 0.55 <= PdfWriter.PAGE_DIMENSIONS["Custom_Comic"][0] - 100
    )


def pdf_text(pdf: bytes) -> str:
    streams = re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf, re.DOTALL)
    pieces = []
    for stream in streams:
        try:
            pieces.append(zlib.decompress(stream).decode("latin1", "replace"))
        except zlib.error:
            pieces.append(stream.decode("latin1", "replace"))
    for offset in range(len(pdf) - 1):
        if pdf[offset] != 0x78 or pdf[offset + 1] not in (0x01, 0x5E, 0x9C, 0xDA):
            continue
        decoder = zlib.decompressobj()
        try:
            decoded = decoder.decompress(pdf[offset:])
        except zlib.error:
            continue
        text = decoded.decode("latin1", "replace")
        if decoder.eof and text and text not in pieces:
            pieces.append(text)
    return "\n".join(pieces)


def test_a_page_without_stored_image_bytes_is_an_error_not_placeholder_art():
    with pytest.raises(ExportIncompleteError, match="Page 2 has no stored image"):
        PdfWriter().build_pdf(
            "no-art",
            "No art",
            True,
            [{"page_number": 1, "image_bytes": placeholder_png()}, {"page_number": 2}],
        )
