"""Render an overlay scene (see ``overlay``) as a PNG, a PDF, an HTML viewer and a Markdown report."""

from __future__ import annotations

import base64
import ctypes
import html
import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import quote

from . import overlay as ov

# Bold sans fonts by platform; Pillow searches the system font folders for these names.
_FONT_FILES = ("Arial Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf", "DejaVuSans-Bold.ttf",
               "Helvetica.ttc")


@lru_cache(maxsize=None)
def font(size: int):
    from PIL import ImageFont

    for name in _FONT_FILES:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:  # pragma: no cover - Pillow < 10.1
        return ImageFont.load_default()


def measure(text: str, size: int) -> float:
    """Text width in pixels, in the font the PNG is drawn with."""
    return font(size).getlength(text)


def ink_sampler(page_png: Path, factor: int = 4, threshold: int = 215, reach: int = 2):
    """Return ``ink(x, y)``: is there drawn linework within a few pixels of this point of page.png?"""
    from PIL import Image, ImageFilter

    small = Image.open(page_png).convert("L").reduce(factor).filter(ImageFilter.MinFilter(2 * reach + 1))
    px, (w, h) = small.load(), small.size

    def ink(x: float, y: float) -> bool:
        i, j = int(x / factor), int(y / factor)
        return 0 <= i < w and 0 <= j < h and px[i, j] < threshold

    return ink


def _rgb(colour: str) -> tuple[int, int, int]:
    c = colour.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _rgba(colour: str, alpha: float = 1.0) -> tuple[int, int, int, int]:
    return (*_rgb(colour), round(255 * alpha))


def _visible(shapes: Iterable[dict], layers: Optional[set[str]]) -> list[dict]:
    return [s for s in shapes if layers is None or s["layer"] in layers or s["layer"] == "legend"]


def _dashes(pts: list[list[float]], pattern: list[float]) -> list[list[tuple[float, float]]]:
    """Cut a polyline into the 'on' pieces of a dash pattern."""
    out, i, left, on = [], 0, float(pattern[0]), True
    for a, b in zip(pts, pts[1:]):
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        if length == 0:
            continue
        pos = 0.0
        while pos < length - 1e-9:
            step = min(left, length - pos)
            if on:
                out.append([(a[0] + (b[0] - a[0]) * t / length, a[1] + (b[1] - a[1]) * t / length)
                            for t in (pos, pos + step)])
            pos += step
            left -= step
            if left <= 1e-9:
                i = (i + 1) % len(pattern)
                left, on = float(pattern[i]), not on
    return out


def _corners(box: list[float]) -> list[list[float]]:
    x0, y0, x1, y1 = box
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]


# ------------------------------------------------------------------- PNG ----

def render_png(scene: dict, page_png: Path, out: Path, layers: Optional[set[str]] = None,
               legend: Optional[tuple[list[dict], int]] = None):
    """Draw the scene on the page render. Returns the PIL image."""
    from PIL import Image, ImageDraw

    base = Image.open(page_png).convert("RGB")
    extra_shapes, extra = legend or ([], 0)
    img = Image.new("RGB", (base.width, base.height + extra), "white")
    img.paste(base, (0, 0))
    d = ImageDraw.Draw(img, "RGBA")
    for s in _visible(scene["shapes"], layers) + extra_shapes:
        kind = s["t"]
        if kind == "rect":
            if s.get("fill"):
                d.rectangle(s["box"], fill=_rgba(s["fill"], s.get("alpha", 1.0)))
            if s.get("dash"):
                for seg in _dashes(_corners(s["box"]), s["dash"]):
                    d.line(seg, fill=_rgba(s["stroke"]), width=s["w"])
            else:
                d.rectangle(s["box"], outline=_rgba(s["stroke"]), width=s["w"])
        elif kind == "line":
            ink = _rgba(s["stroke"], s.get("alpha", 1.0))
            pts = [tuple(p) for p in s["pts"]]
            if s.get("dash"):
                for seg in _dashes(s["pts"], s["dash"]):
                    d.line(seg, fill=ink, width=s["w"])
            else:
                d.line(pts, fill=ink, width=s["w"], joint="curve")
        elif kind == "poly":
            d.polygon([tuple(p) for p in s["pts"]], fill=_rgba(s["fill"]), outline=_rgba(s["stroke"]),
                      width=s["w"])
        elif kind == "circle":
            (cx, cy), r = s["c"], s["r"]
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_rgba(s["fill"]))
        elif kind == "label":
            d.rounded_rectangle([s["x"], s["y"], s["x"] + s["w"], s["y"] + s["h"]], radius=5,
                                fill=_rgba(s["bg"]), outline=_rgba(s["border"]), width=2)
            d.text((s["x"] + ov.PAD_X, s["y"] + s["h"] / 2 + s["size"] * 0.36), s["text"],
                   font=font(s["size"]), fill=_rgba(s["colour"]), anchor="ls")
        elif kind == "text":
            d.text((s["x"], s["y"]), s["text"], font=font(s["size"]), fill=_rgba(s["colour"]), anchor="ls")
    img.save(out)
    return img


# ------------------------------------------------------------------- PDF ----

def render_pdf(scene: dict, pdf_path: str, page_no: int, rotation: int, out: Path,
               layers: Optional[set[str]] = None, legend: Optional[tuple[list[dict], int]] = None) -> None:
    """Copy the source page into a new one-page PDF and draw the scene on it as vectors.

    The drawing stays vector and the labels are real text, so the result can be
    zoomed without loss and searched for a tag.
    """
    import pypdfium2 as pdfium
    import pypdfium2.raw as c

    from .pdf import unrotate_norm_point, upright_rotation

    src = pdfium.PdfDocument(pdf_path)
    doc = pdfium.PdfDocument.new()
    try:
        doc.import_pages(src, [page_no - 1])
        page = doc[0]
        total = upright_rotation(page, rotation)
        l0, b0, r0, t0 = page.get_bbox()
        uw, uh = r0 - l0, t0 - b0
        width, height = scene["width"], scene["height"]
        unit = (uw if total % 180 == 0 else uh) / width  # points per pixel of page.png

        def pt(x: float, y: float) -> tuple[float, float]:
            u, v = unrotate_norm_point(x / width, y / height, total)
            return l0 + u * uw, t0 - v * uh

        if rotation:
            page.set_rotation(total)
        extra_shapes, extra = legend or ([], 0)
        if extra:  # make room under the upright page for the legend
            d = extra * unit
            box = {0: (l0, b0 - d, r0, t0), 90: (l0, b0, r0 + d, t0),
                   180: (l0, b0, r0, t0 + d), 270: (l0 - d, b0, r0, t0)}[total]
            page.set_mediabox(*box)
            page.set_cropbox(*box)

        bold = c.FPDFText_LoadStandardFont(doc.raw, b"Helvetica-Bold")
        theta = math.radians(total)

        def path(points: list, closed: bool):
            obj = c.FPDFPageObj_CreateNewPath(*pt(*points[0]))
            for p in points[1:]:
                c.FPDFPath_LineTo(obj, *pt(*p))
            if closed:
                c.FPDFPath_Close(obj)
            return obj

        def paint(obj, stroke: Optional[str] = None, w: float = 0, fill: Optional[str] = None,
                  fill_alpha: float = 1.0, stroke_alpha: float = 1.0, dash: Optional[list] = None) -> None:
            if stroke:
                c.FPDFPageObj_SetStrokeColor(obj, *_rgba(stroke, stroke_alpha))
                c.FPDFPageObj_SetStrokeWidth(obj, w * unit)
                c.FPDFPageObj_SetLineJoin(obj, c.FPDF_LINEJOIN_ROUND)
                c.FPDFPageObj_SetLineCap(obj, c.FPDF_LINECAP_BUTT if dash else c.FPDF_LINECAP_ROUND)
            if fill:
                c.FPDFPageObj_SetFillColor(obj, *_rgba(fill, fill_alpha))
            if dash:
                arr = (ctypes.c_float * len(dash))(*[v * unit for v in dash])
                c.FPDFPageObj_SetDashArray(obj, arr, len(dash), 0)
            c.FPDFPath_SetDrawMode(obj, c.FPDF_FILLMODE_ALTERNATE if fill else c.FPDF_FILLMODE_NONE,
                                   bool(stroke))
            c.FPDFPage_InsertObject(page.raw, obj)

        def text(x: float, baseline: float, s: str, size: float, colour: str) -> None:
            obj = c.FPDFPageObj_CreateTextObj(doc.raw, bold, size * unit)
            # The standard PDF fonts cover Latin-1 only.
            data = (s.encode("latin-1", "replace").decode("latin-1") + "\x00").encode("utf-16-le")
            buf = ctypes.create_string_buffer(data, len(data))
            c.FPDFText_SetText(obj, ctypes.cast(buf, ctypes.POINTER(ctypes.c_ushort)))
            c.FPDFPageObj_SetFillColor(obj, *_rgba(colour))
            px, py = pt(x, baseline)
            # Turn the text so that it reads upright on the displayed page.
            c.FPDFPageObj_Transform(obj, math.cos(theta), math.sin(theta), -math.sin(theta),
                                    math.cos(theta), px, py)
            c.FPDFPage_InsertObject(page.raw, obj)

        for s in _visible(scene["shapes"], layers) + extra_shapes:
            kind = s["t"]
            if kind == "rect":
                paint(path(_corners(s["box"])[:4], True), s["stroke"], s["w"], s.get("fill"),
                      s.get("alpha", 1.0), dash=s.get("dash"))
            elif kind == "line":
                paint(path(s["pts"], False), s["stroke"], s["w"], stroke_alpha=s.get("alpha", 1.0),
                      dash=s.get("dash"))
            elif kind == "poly":
                paint(path(s["pts"], True), s["stroke"], s["w"], s["fill"])
            elif kind == "circle":
                (cx, cy), r = s["c"], s["r"]
                ring = [[cx + r * math.cos(a * math.pi / 8), cy + r * math.sin(a * math.pi / 8)]
                        for a in range(16)]
                paint(path(ring, True), fill=s["fill"])
            elif kind == "label":
                box = [s["x"], s["y"], s["x"] + s["w"], s["y"] + s["h"]]
                paint(path(_corners(box)[:4], True), s["border"], 2, s["bg"])
                text(s["x"] + ov.PAD_X, s["y"] + s["h"] / 2 + s["size"] * 0.36, s["text"], s["size"],
                     s["colour"])
            elif kind == "text":
                text(s["x"], s["y"], s["text"], s["size"], s["colour"])

        c.FPDFPage_GenerateContent(page.raw)
        doc.save(str(out))
        c.FPDFFont_Close(bold)
        page.close()
    finally:
        doc.close()
        src.close()


# ------------------------------------------------------------------ HTML ----

def _round(obj):
    if isinstance(obj, float):
        return round(obj, 1)
    if isinstance(obj, dict):
        return {k: _round(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_round(v) for v in obj]
    return obj


def render_html(scene: dict, page_png: Path, out: Path, title: str, subtitle: str = "") -> None:
    """Write a self-contained viewer: the page render with the scene as a clickable overlay."""
    template = Path(__file__).with_name("overlay_viewer.html").read_text(encoding="utf-8")
    data = {
        "title": title, "subtitle": subtitle, "width": scene["width"], "height": scene["height"],
        "layers": scene["layers"], "notes": scene["notes"], "textChecked": scene["text_checked"],
        "statusText": ov.STATUS_TEXT,
        "shapes": _round(scene["shapes"]),
        "items": {k: {"layer": v["layer"], "label": v["label"], "box": _round(v["box"]),
                      "record": v["record"], "check": _round(v["check"])}
                  for k, v in scene["items"].items()},
    }
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    image = "data:image/png;base64," + base64.b64encode(Path(page_png).read_bytes()).decode("ascii")
    page = (template.replace("__TITLE__", html.escape(title))
            .replace("/*__DATA__*/null", payload).replace("__IMAGE__", image))
    out.write_text(page, encoding="utf-8")


# ---------------------------------------------------------------- report ----

def _cell(value: object) -> str:
    return str(value if value not in (None, "") else "").replace("|", "\\|").replace("\n", " ")


def _tiles_at(box: Optional[list[float]], tiles: Optional[list[dict]]) -> str:
    if not box or not tiles:
        return ""
    cx, cy = ov.centre(box)
    return ", ".join(t["name"] for t in tiles
                     if t["px"][0] <= cx <= t["px"][2] and t["px"][1] <= cy <= t["px"][3])


def finding(it: dict) -> str:
    """One sentence on what the text check found for an entity."""
    check = it["check"]
    if it["layer"] == "unclaimed":
        return "printed on the drawing, but nowhere in the extraction"
    parts = []
    if check["status"] == ov.ELSEWHERE:
        parts.append("text is printed outside the box")
    elif check["status"] == ov.NOT_FOUND:
        missing = ", ".join(check.get("missing") or [])
        parts.append(f"parts are printed, but not together: {missing}" if check.get("apart")
                     else f"not printed on the page: {missing}")
    elif check["status"] == ov.CONFIRMED:
        parts.append("printed text matches")
    if check.get("box"):
        parts.append(f"box is {check['box']}")
    return "; ".join(parts) or "not checked"


def render_report(scene: dict, out: Path, title: str, tiles: Optional[list[dict]] = None,
                  viewer: Optional[str] = None) -> None:
    """Write the text-check results as Markdown. With ``viewer``, ids link to that entity in the HTML viewer."""
    items = scene["items"]

    def ref(item_id: str) -> str:
        return f"[{_cell(item_id)}]({viewer}#{quote(item_id, safe='')})" if viewer else _cell(item_id)

    lines = [f"# Overlay check: {title}", "", ov.line_mode(scene), ""]
    if not scene["text_checked"]:
        lines += ["This page has no text layer and no OCR hints, so printed text was not compared "
                  "with the extraction. The overlay shows positions only.", ""]
    lines += ["| Layer | Drawn | Text matches | Text outside box | Not printed | Not checked |",
              "|---|---|---|---|---|---|"]
    for layer in scene["layers"]:
        mine = [it for it in items.values() if it["layer"] == layer["key"]]
        if not mine:
            continue
        n = {s: sum(1 for it in mine if it["check"]["status"] == s)
             for s in (ov.CONFIRMED, ov.ELSEWHERE, ov.NOT_FOUND, ov.UNCHECKED)}
        lines.append(f"| {layer['title']} | {len(mine)} | {n[ov.CONFIRMED]} | {n[ov.ELSEWHERE]} | "
                     f"{n[ov.NOT_FOUND]} | {n[ov.UNCHECKED]} |")
    todo = ov.problems(scene)
    lines += ["", f"## To look at first ({len(todo)})", ""]
    if todo:
        lines += ["| Layer | Id | Extracted text | Finding | Printed in the box | Tiles |",
                  "|---|---|---|---|---|---|"]
        for item_id, it in todo:
            lines.append(f"| {ov.TITLE[it['layer']]} | {ref(item_id)} | {_cell(it['label'])} | "
                         f"{_cell(finding(it))} | {_cell(it['check'].get('printed'))} | "
                         f"{_tiles_at(it['box'], tiles)} |")
    else:
        lines.append("Nothing stands out.")
    if scene["notes"]:
        lines += ["", "## Not drawn", ""] + [f"- {n}" for n in scene["notes"]]
    lines += ["", "## Everything drawn", "", "| Layer | Id | Extracted text | Finding | Tiles |",
              "|---|---|---|---|---|"]
    for item_id, it in items.items():
        if it["layer"] in ("signals", "measures", "unclaimed"):
            continue
        lines.append(f"| {ov.TITLE[it['layer']]} | {ref(item_id)} | {_cell(it['label'])} | "
                     f"{_cell(finding(it))} | {_tiles_at(it['box'], tiles)} |")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
