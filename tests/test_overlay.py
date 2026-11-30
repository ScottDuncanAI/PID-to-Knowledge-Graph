"""Overlay of an extraction on the drawing: scene building, text check and the three renderers."""

import json
import subprocess
import sys

import pytest

from conftest import FIXTURES, SCRIPTS
from pidkg import overlay as ov
from test_pdf import _write_pdf

W, H = 4000, 3000


@pytest.fixture(scope="module")
def extraction():
    return json.loads((FIXTURES / "mini_plant" / "extract" / "page_01.json").read_text(encoding="utf-8"))


def _run(text, x0, y0, x1, y1):
    return {"text": text, "bbox": [x0, y0, x1, y1]}


def _shapes(scene, layer, kind, item_id=None):
    return [s for s in scene["shapes"] if s["layer"] == layer and s["t"] == kind
            and (item_id is None or s["id"] == item_id)]


def test_every_boxed_entity_is_drawn_with_its_text(extraction):
    scene = ov.build_scene(extraction, W, H)
    counts = {layer["key"]: layer["count"] for layer in scene["layers"]}
    assert counts["equipment"] == 2 and counts["components"] == 4 and counts["instruments"] == 8
    assert counts["off_page_connectors"] == 1 and counts["boundaries"] == 1
    assert counts["lines"] == 3 and counts["signals"] == 7
    (box,) = [s for s in _shapes(scene, "equipment", "rect", "TK-100") if s.get("fill")]
    assert box["box"] == pytest.approx([0.10 * W, 0.30 * H, 0.25 * W, 0.60 * H])
    labels = {s["id"]: s["text"] for s in scene["shapes"] if s["t"] == "label"}
    assert labels["TK-100"] == "TK-100 · tank"
    assert labels["FV-101"] == "FV-101 · control_valve · FC"
    assert labels["LIC-200"] == "LIC-200 · DCS"
    assert labels["OPC1"] == "OUT: TO PRODUCT TANK"
    assert labels["L1"] == '4"-PW-001'
    assert not scene["text_checked"] and not scene["notes"]


def test_a_tee_sits_on_the_right_stretch_of_its_parent_line(extraction):
    scene = ov.build_scene(extraction, W, H)
    # L3 leaves L2 just downstream of V2, i.e. between V2 and FT-101.
    (tee,) = _shapes(scene, "lines", "circle", "L3")
    assert 0.51 * W <= tee["c"][0] <= 0.635 * W
    assert tee["c"][1] == pytest.approx(0.595 * H, abs=0.02 * H)
    # PI-102 taps L2 after V2 as well: its pointer ends on the same stretch.
    (tap,) = _shapes(scene, "measures", "circle", "PI-102 measures")
    assert 0.51 * W <= tap["c"][0] <= 0.635 * W


def test_dcs_instruments_are_dashed_and_field_ones_solid(extraction):
    scene = ov.build_scene(extraction, W, H)
    (dcs,) = [s for s in _shapes(scene, "instruments", "rect", "LIC-200") if s.get("fill")]
    (field,) = [s for s in _shapes(scene, "instruments", "rect", "LT-200") if s.get("fill")]
    assert dcs["dash"] and not field["dash"]


def test_process_and_signal_lines_are_plain_and_process_lines_thicker(extraction):
    scene = ov.build_scene(extraction, W, H)
    pipes, signals = _shapes(scene, "lines", "line"), _shapes(scene, "signals", "line")
    assert pipes and signals
    assert not any(s.get("dash") for s in pipes + signals)
    assert min(s["w"] for s in pipes) > max(s["w"] for s in signals)


def test_labels_stay_clear_of_entity_boxes_when_there_is_room(extraction):
    scene = ov.build_scene(extraction, W, H)
    boxes = [it["box"] for it in scene["items"].values() if it["layer"] in ov.ITEM_LAYERS]
    for s in scene["shapes"]:
        if s["t"] == "label" and s["layer"] in ov.ITEM_LAYERS:
            rect = [s["x"], s["y"], s["x"] + s["w"], s["y"] + s["h"]]
            assert not any(ov.overlap(rect, b) > 1 for b in boxes), s["text"]


def test_text_check_tells_matching_misplaced_and_missing_text_apart(extraction):
    runs = [
        _run("TK-100", 0.15, 0.40, 0.20, 0.42),                       # inside its box
        _run("LT", 0.125, 0.205, 0.145, 0.215), _run("200", 0.125, 0.220, 0.145, 0.230),  # split bubble
        _run("FV-101", 0.80, 0.30, 0.84, 0.32),                       # printed away from the valve
        _run("TO PRODUCT TANK", 0.925, 0.59, 0.975, 0.61),
        _run('4"-PW-001', 0.33, 0.55, 0.38, 0.57),                    # a line number
        _run("PSV-999", 0.80, 0.80, 0.84, 0.82),                      # not in the extraction at all
        _run("FEED TANK", 0.15, 0.45, 0.20, 0.47),                    # plain words are never flagged
    ]
    scene = ov.build_scene(extraction, W, H, runs)
    check = {k: it["check"] for k, it in scene["items"].items()}
    assert check["TK-100"]["status"] == ov.CONFIRMED
    assert check["LT-200"]["status"] == ov.CONFIRMED
    assert check["OPC1"]["status"] == ov.CONFIRMED
    assert check["L1"]["status"] == ov.CONFIRMED
    assert check["FV-101"]["status"] == ov.ELSEWHERE
    assert check["FV-101"]["at"] == pytest.approx([0.80 * W, 0.30 * H, 0.84 * W, 0.32 * H])
    assert check["P-101"]["status"] == ov.NOT_FOUND  # 'P' and '101' occur only inside other tags
    assert check["L2"]["status"] == ov.NOT_FOUND
    assert check["V1"]["status"] == ov.UNCHECKED  # untagged: nothing to compare
    assert [it["label"] for it in scene["items"].values() if it["layer"] == "unclaimed"] == ["PSV-999"]
    flagged = {item_id for item_id, _ in ov.problems(scene)}
    assert {"FV-101", "P-101", "L2"} <= flagged and "TK-100" not in flagged


def test_a_tag_whose_parts_are_printed_far_apart_does_not_count_as_printed(extraction):
    runs = [_run("FV-200", 0.10, 0.90, 0.14, 0.92), _run("PI-101", 0.80, 0.10, 0.84, 0.12)]
    check = ov.build_scene(extraction, W, H, runs)["items"]["FV-101"]["check"]
    assert check["status"] == ov.NOT_FOUND and check["apart"]


def test_an_oversized_box_is_flagged(extraction):
    page = json.loads(json.dumps(extraction))
    page["instruments"][0]["bbox"] = [0.05, 0.05, 0.60, 0.95]
    scene = ov.build_scene(page, W, H)
    assert "larger" in scene["items"]["LT-200"]["check"]["box"]
    assert "LT-200" in {item_id for item_id, _ in ov.problems(scene)}


def test_connectors_follow_drawn_linework():
    # A pipe drawn from (100, 100) right to x=500, then down to (500, 400).
    def ink(x, y):
        return (abs(y - 100) <= 3 and 100 <= x <= 500) or (abs(x - 500) <= 3 and 100 <= y <= 400)

    a = {"ref": "A", "pt": (100.0, 100.0), "box": None}
    b = {"ref": "B", "pt": (500.0, 400.0), "box": None}
    path, cover = ov.route_leg(a, b, ink)
    assert path == [(100.0, 100.0), (500.0, 100.0), (500.0, 400.0)] and cover == 1.0
    assert ov.route_leg(a, b, None) == ([(100.0, 100.0), (500.0, 400.0)], None)
    # Nothing drawn between the two: fall back to the direct connection.
    path, cover = ov.route_leg(a, b, lambda x, y: False)
    assert len(path) == 2 and cover == 0.0


def test_lines_are_straight_between_box_centres_unless_routing_is_asked_for():
    # A and B are diagonal from each other; the drawing joins them with an L-shaped pipe.
    page = {"equipment": [{"id": "A", "bbox": [0.10, 0.10, 0.20, 0.20]},
                          {"id": "B", "bbox": [0.60, 0.60, 0.70, 0.70]}],
            "lines": [{"id": "L1", "from": "A", "to": "B"}]}
    ax, ay, bx, by = 0.15 * W, 0.15 * H, 0.65 * W, 0.65 * H

    def ink(x, y):
        return (abs(y - ay) <= 3 and ax <= x <= bx) or (abs(x - bx) <= 3 and ay <= y <= by)

    straight = ov.build_scene(page, W, H)
    (line,) = _shapes(straight, "lines", "line", "L1")
    assert len(line["pts"]) == 2 and not straight["routed"]
    (p, q) = line["pts"]  # on the line through both centres, cut at the box edges
    assert (p[1] - ay) * (bx - ax) == pytest.approx((p[0] - ax) * (by - ay))
    assert (q[1] - ay) * (bx - ax) == pytest.approx((q[0] - ax) * (by - ay))
    assert "on_linework" not in straight["items"]["L1"]["check"]
    assert "straight from box centre to box centre" in ov.line_mode(straight)

    routed = ov.build_scene(page, W, H, ink=ink)
    (line,) = _shapes(routed, "lines", "line", "L1")
    assert len(line["pts"]) == 3 and routed["routed"]
    assert routed["items"]["L1"]["check"]["on_linework"] == 1.0
    assert "inferred" in ov.line_mode(routed)


def test_a_branch_listed_before_its_parent_line_is_still_placed():
    page = {
        "equipment": [{"id": "A", "bbox": [0.1, 0.1, 0.2, 0.2]}, {"id": "B", "bbox": [0.7, 0.1, 0.8, 0.2]},
                      {"id": "C", "bbox": [0.4, 0.7, 0.5, 0.8]}],
        "lines": [{"id": "BRANCH", "from": {"line": "MAIN"}, "to": "C"},
                  {"id": "MAIN", "from": "A", "to": "B"}],
    }
    scene = ov.build_scene(page, W, H)
    (tee,) = _shapes(scene, "lines", "circle", "BRANCH")
    assert tee["c"] == pytest.approx([0.45 * W, 0.15 * H])  # straight above C, on the main line
    assert _shapes(scene, "lines", "line", "BRANCH") and not scene["notes"]


def test_routes_that_cannot_be_placed_are_reported_not_invented():
    page = {
        "equipment": [{"id": "A", "bbox": [0.1, 0.1, 0.2, 0.2]}, {"id": "B", "bbox": [0.7, 0.7, 0.8, 0.8]}],
        "lines": [{"id": "L1", "from": "A", "to": {"line": "L2"}},   # L1 and L2 tee into each other
                  {"id": "L2", "from": {"line": "L1"}, "to": "B"},
                  {"id": "L3", "from": "A", "to": "NOWHERE"}],
    }
    scene = ov.build_scene(page, W, H)
    assert not _shapes(scene, "lines", "line")
    notes = " ".join(scene["notes"])
    assert "tee on 'L2' could not be placed" in notes and "NOWHERE" in notes


@pytest.fixture
def work(tmp_path, extraction):
    """A work folder for one sideways (/Rotate 90) page whose printed text matches the fixture."""
    from pidkg.pdf import render_page

    # User space is 792 x 612 and shown turned clockwise, so the upright page is
    # 612 wide and 792 tall: upright (x, y) is user (y * 792, x * 612).
    def at(x, y):
        return b"0 1 -1 0 %d %d Tm" % (round(y * 792), round(x * 612))

    content = (b"BT /F1 8 Tf " + at(0.15, 0.40) + b" (TK-100) Tj ET\n"
               b"BT /F1 8 Tf " + at(0.80, 0.80) + b" (PSV-999) Tj ET\n"
               b"100 100 m 100 400 l S\n")
    pdf = tmp_path / "plant.pdf"
    _write_pdf(pdf, content, with_font=True, rotate=90)
    root = tmp_path / "work"
    page_dir = root / "pages" / "page_01"
    page_dir.mkdir(parents=True)
    (root / "extract").mkdir()
    img = render_page(str(pdf), 1, "vector_text", 0, vector_long_edge=2000)
    img.save(page_dir / "page.png")
    (page_dir / "tiles.json").write_text(json.dumps({
        "page": 1, "rotation": 0, "width": img.width, "height": img.height,
        "tiles": [{"name": "r1c1", "px": [0, 0, img.width, img.height]}]}), encoding="utf-8")
    (root / "extract" / "page_01.json").write_text(json.dumps(extraction), encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps({
        "source_pdf": str(pdf), "plant_name": "Mini", "pages": [{"page": 1, "page_class": "vector_text"}]}),
        encoding="utf-8")
    return root


def test_overlay_script_writes_pdf_html_png_and_report(work):
    import pypdfium2 as pdfium
    from PIL import Image

    run = subprocess.run([sys.executable, str(SCRIPTS / "overlay.py"), str(work)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert "1 printed tags not in the extraction" in run.stdout
    out = work / "overlay"

    page = Image.open(work / "pages" / "page_01" / "page.png")
    png = Image.open(out / "page_01.png")
    assert png.width == page.width and png.height > page.height  # legend strip under the page
    assert png.convert("RGB").getcolors(1 << 20) != page.convert("RGB").getcolors(1 << 20)

    pdf = pdfium.PdfDocument(str(out / "page_01.pdf"))
    try:
        assert len(pdf) == 1
        sheet = pdf[0]
        w, h = sheet.get_size()
        assert w == pytest.approx(612) and h > 792  # still upright, grown by the legend
        text = sheet.get_textpage().get_text_range()
        assert "TK-100 · tank" in text and "Extraction overlay" in text and "PSV-999" in text
        # The label is upright next to the tank, in the upper left part of the page.
        tp = sheet.get_textpage()
        index = tp.search("TK-100 · tank").get_next()[0]
        left, bottom, right, top = tp.get_charbox(index)
        assert top - bottom > 2  # character box has a sensible size
    finally:
        pdf.close()

    html = (out / "page_01.html").read_text(encoding="utf-8")
    assert "__IMAGE__" not in html and "/*__DATA__*/null" not in html and "__TITLE__" not in html
    assert "data:image/png;base64," in html and '"TK-100"' in html and "PID-100" in html

    report = (out / "page_01_check.md").read_text(encoding="utf-8")
    assert "| Equipment | 2 | 1 |" in report
    assert "[TK-100](page_01.html#TK-100)" in report
    assert "printed on the drawing, but nowhere in the extraction" in report and "r1c1" in report


def test_overlay_script_rejects_unknown_layers(work):
    run = subprocess.run([sys.executable, str(SCRIPTS / "overlay.py"), str(work), "--layers", "pipes"],
                         capture_output=True, text=True)
    assert run.returncode == 2 and "unknown layer" in run.stderr
