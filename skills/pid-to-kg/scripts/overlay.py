#!/usr/bin/env python3
"""Draw a page extraction on top of the drawing, to check it by eye.

Every extracted entity is drawn over the page in a colour per kind, with its
extracted text next to it, so both the position and the reading can be
checked against the drawing. For each page this writes, under <work>/overlay/:

    page_NN.pdf        the source page (still vector) with the overlay; labels are searchable text
    page_NN.html       interactive viewer: zoom, layer switches, click an entity to see its record
    page_NN.png        the overlay on the full-resolution render
    page_NN_check.md   text check: extracted tags compared with the text printed in their boxes

Lines and signals carry no geometry in the extraction, so both are drawn as
plain straight lines from box centre to box centre: process lines thick,
signals thin. They show exactly the connectivity that was extracted, not the
pipe route, so a wrong connection stands out. With --route, process lines
instead follow the drawn linework where it can be found (route inference,
which can make a wrong connection look plausible).

Where the page has text (a text layer, or OCR hints from make_hints.py), a
label gets a tick when its text is printed inside the box, a question mark
when it is printed outside it (a dashed pointer shows where), and a cross when
it is not printed on the page. Printed tag-like text that the extraction never
mentions is highlighted in yellow.

Usage:
    python overlay.py work/my-plant [--pages 4] [--layers equipment,lines] [--formats pdf,html] [--route]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pidkg import overlay as ov  # noqa: E402
from pidkg import overlay_render as render  # noqa: E402
from render_pages import parse_pages  # noqa: E402

TEXT_LAYER_CLASSES = {"vector_text", "raster_with_text", "hybrid"}
FORMATS = ("pdf", "html", "png", "report")


def page_text(work: Path, manifest: dict, page_no: int, rotation: int) -> tuple[list[dict] | None, str]:
    """Text runs for the page and where they came from."""
    info = manifest["pages"][page_no - 1]
    pdf = Path(manifest["source_pdf"])
    if info["page_class"] in TEXT_LAYER_CLASSES and pdf.exists():
        from pidkg.pdf import text_runs

        return text_runs(str(pdf), page_no, rotation), "PDF text layer"
    hints = work / "hints" / f"page_{page_no:02d}.json"
    if hints.exists():
        runs = json.loads(hints.read_text(encoding="utf-8")).get("runs") or []
        if runs:
            return runs, "OCR hints"
    return None, "none"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--pages", help="pages to draw, e.g. '4' or '2-5' (default: every page with an extraction)")
    ap.add_argument("--layers", help="layers to draw in the PDF and PNG, comma-separated (default: all). "
                                     "One of: " + ", ".join(k for k, _, _ in ov.LAYERS))
    ap.add_argument("--formats", default=",".join(FORMATS),
                    help="outputs to write, comma-separated (default: %(default)s)")
    ap.add_argument("--no-legend", action="store_true", help="leave out the legend strip under the page")
    ap.add_argument("--route", action="store_true",
                    help="infer process line routes along the drawn linework instead of drawing "
                         "straight lines between box centres")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

    keys = [k for k, _, _ in ov.LAYERS]
    layers = None
    if args.layers:
        layers = {k.strip() for k in args.layers.split(",") if k.strip()}
        if layers - set(keys):
            print(f"error: unknown layer(s) {sorted(layers - set(keys))}; choose from {keys}", file=sys.stderr)
            return 2
    formats = {f.strip() for f in args.formats.split(",") if f.strip()}
    if formats - set(FORMATS):
        print(f"error: unknown format(s) {sorted(formats - set(FORMATS))}; choose from {list(FORMATS)}",
              file=sys.stderr)
        return 2

    manifest = json.loads((args.work / "manifest.json").read_text(encoding="utf-8"))
    extracted = sorted(int(p.stem.split("_")[1]) for p in (args.work / "extract").glob("page_*.json"))
    pages = parse_pages(args.pages, len(manifest["pages"]), extracted)
    if not pages:
        print("error: no extracted pages found under <work>/extract", file=sys.stderr)
        return 2
    out_dir = args.work / "overlay"
    out_dir.mkdir(exist_ok=True)
    pdf = Path(manifest["source_pdf"])

    for page_no in pages:
        name = f"page_{page_no:02d}"
        extract_file = args.work / "extract" / f"{name}.json"
        page_dir = args.work / "pages" / name
        if not extract_file.exists() or not (page_dir / "page.png").exists():
            print(f"page {page_no}: needs both {extract_file.name} and a render (render_pages.py), skipped")
            continue
        extraction = json.loads(extract_file.read_text(encoding="utf-8"))
        meta = json.loads((page_dir / "tiles.json").read_text(encoding="utf-8"))
        runs, source = page_text(args.work, manifest, page_no, meta["rotation"])
        ink = render.ink_sampler(page_dir / "page.png") if args.route else None
        scene = ov.build_scene(extraction, meta["width"], meta["height"], runs, render.measure, ink)

        sheet = extraction.get("sheet") or {}
        title = " ".join(str(v) for v in (sheet.get("drawing_number"), sheet.get("title")) if v)
        title = f"{title or manifest.get('plant_name') or args.work.name} (page {page_no})"
        legend = None if args.no_legend else ov.legend_shapes(scene, f"Extraction overlay: {title}",
                                                              render.measure)
        written = []
        if "pdf" in formats:
            if pdf.exists():
                render.render_pdf(scene, str(pdf), page_no, meta["rotation"], out_dir / f"{name}.pdf",
                                  layers, legend)
                written.append(f"{name}.pdf")
            else:
                print(f"page {page_no}: source PDF {pdf} not found, PDF overlay skipped")
        if "html" in formats:
            lines = "routes inferred along linework" if scene["routed"] else "straight between box centres"
            render.render_html(scene, page_dir / "page.png", out_dir / f"{name}.html", title,
                               f"text check against: {source} · process lines: {lines}")
            written.append(f"{name}.html")
        if "png" in formats:
            render.render_png(scene, page_dir / "page.png", out_dir / f"{name}.png", layers, legend)
            written.append(f"{name}.png")
        if "report" in formats:
            render.render_report(scene, out_dir / f"{name}_check.md", title, meta.get("tiles"),
                                 f"{name}.html" if "html" in formats else None)
            written.append(f"{name}_check.md")

        n = {s: sum(1 for it in scene["items"].values() if it["check"]["status"] == s)
             for s in (ov.CONFIRMED, ov.ELSEWHERE, ov.NOT_FOUND)}
        drawn = sum(layer["count"] for layer in scene["layers"] if layer["key"] in ov.ITEM_LAYERS + ["lines"])
        check = (f"text check ({source}): {n[ov.CONFIRMED]} match, {n[ov.ELSEWHERE]} printed outside "
                 f"the box, {n[ov.NOT_FOUND]} not printed, "
                 f"{sum(1 for it in scene['items'].values() if it['layer'] == 'unclaimed')} printed tags "
                 "not in the extraction" if scene["text_checked"] else "no text to check against")
        print(f"page {page_no}: {drawn} entities drawn; {check} -> {out_dir}: {', '.join(written)}")
        print(f"  {ov.line_mode(scene)}")
        for note in scene["notes"]:
            print(f"  note: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
