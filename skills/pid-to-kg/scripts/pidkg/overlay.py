"""Lay a page extraction over the drawing so it can be checked by eye.

``build_scene`` turns one page extraction into a renderer-independent scene:
a list of shapes in pixels of the upright page render (``page.png``), plus one
record per drawn entity. ``overlay_render`` turns the scene into a PNG, a PDF
and an HTML viewer.

Where the page has text (text layer or OCR hints), every extracted tag is
compared with what is printed inside its box, and printed tag-like text the
extraction never mentions is marked.
"""

from __future__ import annotations

import math
import re
from statistics import median
from typing import Callable, Iterable, Optional

# key, title, colour. The first five are boxed entities.
LAYERS = [
    ("equipment", "Equipment", "#d62728"),
    ("components", "Components", "#1f6fd0"),
    ("instruments", "Instruments", "#1a9e3f"),
    ("off_page_connectors", "Off-page connectors", "#8e44c9"),
    ("boundaries", "Boundaries", "#e67e00"),
    ("lines", "Process lines", "#00a0b0"),
    ("signals", "Signals", "#e0218a"),
    ("measures", "Measuring points", "#7a6a00"),
    ("unclaimed", "Printed tags not in the extraction", "#b89500"),
]
ITEM_LAYERS = [k for k, _, _ in LAYERS[:5]]
COLOUR = {k: c for k, _, c in LAYERS}
TITLE = {k: t for k, t, _ in LAYERS}

# Text-check outcomes.
CONFIRMED, ELSEWHERE, NOT_FOUND, UNCHECKED = "confirmed", "elsewhere", "not_found", "unchecked"
STATUS_TEXT = {
    CONFIRMED: "printed text matches",
    ELSEWHERE: "text is printed outside this box",
    NOT_FOUND: "text is not printed on the page",
    UNCHECKED: "not checked",
}
WARN_BG, BAD_BG, OK_MARK = "#fff0b3", "#d40000", "#1a9e3f"

# Sizes in pixels of page.png. render_pages.py picks the resolution so that
# small text is about 32 px high, so fixed sizes suit every page.
FONT = 22
PAD_X, PAD_Y = 6, 3
BOX_W, LINE_W, SIGNAL_W, MEASURE_W = 4, 7, 3, 2
GAP = 5
MAX_LABEL = 64

Measure = Callable[[str, int], float]


def default_measure(text: str, size: int) -> float:
    """Rough text width when no font is at hand (tests, headless use)."""
    return 0.6 * size * len(text)


# ----------------------------------------------------------------- text ----

def alnum(s: object) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(s).upper())


def tokens(s: object) -> list[str]:
    out: list[str] = []
    for t in re.findall(r"[A-Z0-9]+", str(s).upper()):
        if t not in out:
            out.append(t)
    return out


def _strings(obj: object) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


_TAG_LIKE = re.compile(r"^[A-Z0-9][A-Z0-9\-_/.]*( [A-Z0-9][A-Z0-9\-_/.]*)?$")
_BUBBLE_TOP = re.compile(r"^(\d{1,4} )?[A-Z]{1,6}$")
_BUBBLE_NUM = re.compile(r"^\d{2,6}[A-Z]?$")


def tag_like(text: str) -> bool:
    """Short upper-case text with letters and digits: 'FIT-0502', '03VL5102', '03 PT'."""
    return (4 <= len(text) <= 32 and text == text.upper() and bool(_TAG_LIKE.match(text))
            and any(ch.isdigit() for ch in text) and any(ch.isalpha() for ch in text))


# ------------------------------------------------------------- geometry ----

def px_box(bbox: object, width: int, height: int) -> Optional[list[float]]:
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return None
    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    return [x0 * width, y0 * height, x1 * width, y1 * height]


def centre(box: list[float]) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def grow(box: list[float], d: float) -> list[float]:
    return [box[0] - d, box[1] - d, box[2] + d, box[3] + d]


def inside(pt: tuple[float, float], box: list[float]) -> bool:
    return box[0] <= pt[0] <= box[2] and box[1] <= pt[1] <= box[3]


def overlap(a: list[float], b: list[float]) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def exit_point(box: Optional[list[float]], p: tuple[float, float],
               q: tuple[float, float]) -> tuple[float, float]:
    """Where the segment from ``p`` (inside ``box``) towards ``q`` leaves the box."""
    if box is None or not inside(p, box):
        return p
    dx, dy = q[0] - p[0], q[1] - p[1]
    t = 1.0
    if dx > 0:
        t = min(t, (box[2] - p[0]) / dx)
    elif dx < 0:
        t = min(t, (box[0] - p[0]) / dx)
    if dy > 0:
        t = min(t, (box[3] - p[1]) / dy)
    elif dy < 0:
        t = min(t, (box[1] - p[1]) / dy)
    return p[0] + dx * t, p[1] + dy * t


def nearest_on_segment(a: tuple[float, float], b: tuple[float, float], p: tuple[float, float],
                       lo: float = 0.0, hi: float = 1.0) -> tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    d2 = dx * dx + dy * dy
    t = 0.5 if d2 == 0 else ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / d2
    t = max(lo, min(hi, t))
    return a[0] + dx * t, a[1] + dy * t


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _gap(a: list[float], b: list[float]) -> float:
    """Distance between two boxes (0 when they touch or overlap)."""
    return math.hypot(max(a[0] - b[2], b[0] - a[2], 0), max(a[1] - b[3], b[1] - a[3], 0))


# ------------------------------------------------------------ text check ----

class PageText:
    """Text printed on the page: runs with pixel boxes."""

    def __init__(self, runs: list[dict], width: int, height: int):
        self.runs = []
        for r in runs:
            box = px_box(r.get("bbox"), width, height)
            text = str(r.get("text", "")).strip()
            if box and text:
                self.runs.append({"text": text, "box": box, "key": alnum(text)})
        self.hay = "|".join(r["key"] for r in self.runs)
        # Typical text height on this page, in pixels.
        self.size = median(min(r["box"][2] - r["box"][0], r["box"][3] - r["box"][1])
                           for r in self.runs) if self.runs else 0.0

    def in_box(self, box: list[float]) -> list[dict]:
        pad = min(30.0, max(6.0, 0.15 * min(box[2] - box[0], box[3] - box[1])))
        area = grow(box, pad)
        return [r for r in self.runs if inside(centre(r["box"]), area)]

    def check(self, expected: Optional[str], box: list[float]) -> dict:
        """Compare the text an entity should show with what is printed in its box."""
        want = tokens(expected or "")
        if not want:
            return {"status": UNCHECKED}
        found = self.in_box(box)
        hay = "|".join(r["key"] for r in found)
        out = {"expected": expected, "printed": " ".join(r["text"] for r in found)}
        missing = [t for t in want if t not in hay]
        if not missing:
            return dict(out, status=CONFIRMED)
        absent = [t for t in missing if t not in self.hay]
        if absent:
            return dict(out, status=NOT_FOUND, missing=absent)
        # Part of the text may sit just outside the box (a caption above a flag).
        beside = [r for r in self.runs if r not in found and _gap(r["box"], box) <= 5 * self.size]
        if all(t in hay or any(t in r["key"] for r in beside) for t in want):
            hold = [r["box"] for r in beside if any(t in r["key"] for t in missing)]
            return dict(out, status=ELSEWHERE, missing=missing,
                        at=[min(b[0] for b in hold), min(b[1] for b in hold),
                            max(b[2] for b in hold), max(b[3] for b in hold)])
        # Every part is printed somewhere. It counts only if the parts are printed
        # together; point at the nearest such place.
        key = max(want, key=len)
        places = []
        for r in self.runs:
            if key not in r["key"]:
                continue
            reach = 6 * min(r["box"][2] - r["box"][0], r["box"][3] - r["box"][1])
            group = [s for s in self.runs if _gap(s["box"], r["box"]) <= reach]
            near = "|".join(s["key"] for s in group)
            if all(t in near for t in want):
                places.append((r["key"] != alnum(expected), _gap(r["box"], box), r["box"]))
        if not places:
            return dict(out, status=NOT_FOUND, missing=missing, apart=True)
        # Prefer a run that is exactly the tag over one that merely contains it.
        return dict(out, status=ELSEWHERE, missing=missing, at=min(places)[2])

    def find(self, text: str) -> list[dict]:
        key = alnum(text)
        return [r for r in self.runs if key and key in r["key"]]

    def unclaimed(self, boxes: list[list[float]], known: str) -> list[dict]:
        """Tag-like printed text that is in no entity box and nowhere in the extraction."""
        free = [r for r in self.runs
                if not any(inside(centre(r["box"]), grow(b, 6)) for b in boxes)]
        out, used = [], set()
        for i, a in enumerate(free):  # bubble text split over two lines: '03 PT' above '5102'
            if not _BUBBLE_TOP.match(a["text"]):
                continue
            ax0, ay0, ax1, ay1 = a["box"]
            h = ay1 - ay0
            best = None
            for j, d in enumerate(free):
                if j in used or not _BUBBLE_NUM.match(d["text"]):
                    continue
                dx0, dy0, dx1, dy1 = d["box"]
                gap = dy0 - ay1
                if (-0.5 * h <= gap <= 1.5 * h and abs((ax0 + ax1) - (dx0 + dx1)) / 2
                        <= 0.6 * max(ax1 - ax0, dx1 - dx0)):
                    if best is None or gap < best[0]:
                        best = (gap, j, d)
            if best:
                _, j, d = best
                used.update((i, j))
                out.append({"text": f"{a['text']} {d['text']}",
                            "box": [min(ax0, d["box"][0]), ay0, max(ax1, d["box"][2]), d["box"][3]]})
        for i, r in enumerate(free):
            if i not in used and tag_like(r["text"]):
                out.append({"text": r["text"], "box": r["box"]})
        return [u for u in out if alnum(u["text"]) not in known]


# ---------------------------------------------------------------- labels ----

def _clip(text: str, n: int = MAX_LABEL) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3].rstrip() + "..."


def item_label(layer: str, rec: dict) -> str:
    """The extracted text written next to an entity."""
    parts: list[str] = []
    if layer == "equipment":
        parts = [rec.get("tag") or rec["id"], rec.get("kind")]
    elif layer == "components":
        parts = [rec.get("tag") or rec["id"], rec.get("kind")]
        position = {"closed": "NC", "open": "NO"}.get(str(rec.get("normal_position") or "").lower())
        parts += [position, rec.get("fail_position")]
    elif layer == "instruments":
        parts = [rec.get("tag") or rec.get("function") or rec["id"]]
        location = str(rec.get("location") or "").lower()
        if location not in ("", "field", "unknown"):
            parts.append(location.upper())
    elif layer == "off_page_connectors":
        direction = str(rec.get("direction") or "").upper()
        parts = [(direction + ": " if direction else "") + str(rec.get("name") or rec["id"])]
    elif layer == "boundaries":
        direction = str(rec.get("direction") or "")
        parts = [(direction + ": " if direction else "") + str(rec.get("name") or rec["id"])]
    return _clip(" · ".join(str(p) for p in parts if p))


def expected_text(layer: str, rec: dict) -> Optional[str]:
    """The printed text an entity's box should contain, if it has any."""
    if layer == "equipment":
        return (rec.get("attributes") or {}).get("printed_tag") or rec.get("tag")
    if layer in ("off_page_connectors", "boundaries"):
        return rec.get("name")
    return rec.get("tag")


class Placer:
    """Greedy label placement: take the first spot that hides nothing."""

    def __init__(self, width: float, height: float):
        self.width, self.height = width, height
        self.hard: list[list[float]] = []   # entity boxes and labels already placed
        self.soft: list[list[float]] = []   # printed text

    def _cost(self, r: list[float]) -> float:
        cost = 3 * sum(overlap(r, o) for o in self.hard) + sum(overlap(r, o) for o in self.soft)
        outside = (r[2] - r[0]) * (r[3] - r[1]) - overlap(r, [0, 0, self.width, self.height])
        return cost + 10 * outside

    def place(self, spots: list[tuple[float, float]], w: float, h: float) -> tuple[float, float]:
        best, best_cost = spots[0], None
        for x, y in spots:
            cost = self._cost([x, y, x + w, y + h])
            if best_cost is None or cost < best_cost:
                best, best_cost = (x, y), cost
            if cost == 0:
                break
        self.hard.append([best[0], best[1], best[0] + w, best[1] + h])
        return best


def label_size(text: str, measure: Measure, mark: Optional[str] = None, size: int = FONT) -> tuple[float, float]:
    h = size + 2 * PAD_Y + 4
    return measure(text, size) + 2 * PAD_X + (h if mark else 0), h


def label_shapes(layer: str, item_id: Optional[str], text: str, x: float, y: float, measure: Measure,
                 mark: Optional[str] = None, size: int = FONT, colour: Optional[str] = None) -> list[dict]:
    """A text label on a pill, with an optional mark at its right end.

    ``mark`` is 'ok' (tick), 'warn' (question mark) or 'bad' (cross). The marks
    are drawn as strokes so they need no special font.
    """
    w, h = label_size(text, measure, mark, size)
    colour = colour or COLOUR[layer]
    out = [{"t": "label", "layer": layer, "id": item_id, "x": x, "y": y, "w": w, "h": h, "text": text,
            "tw": measure(text, size), "size": size, "top": True,
            "colour": "#ffffff" if mark == "bad" else colour,
            "bg": {"warn": WARN_BG, "bad": BAD_BG}.get(mark, "#ffffff"), "border": colour}]
    if mark:
        cx, cy, s = x + w - h / 2 - 1, y + h / 2, h * 0.26
        ink = {"ok": OK_MARK, "warn": "#8a5a00", "bad": "#ffffff"}[mark]
        strokes = {
            "ok": [[[cx - s, cy], [cx - s * 0.3, cy + s * 0.75], [cx + s, cy - s * 0.8]]],
            "bad": [[[cx - s, cy - s], [cx + s, cy + s]], [[cx - s, cy + s], [cx + s, cy - s]]],
            "warn": [[[cx - s * 0.7, cy - s * 0.5], [cx - s * 0.4, cy - s * 1.1], [cx + s * 0.4, cy - s * 1.1],
                      [cx + s * 0.7, cy - s * 0.5], [cx, cy + s * 0.15], [cx, cy + s * 0.45]],
                     [[cx, cy + s * 0.95], [cx, cy + s * 1.1]]],
        }[mark]
        out += [{"t": "line", "layer": layer, "id": item_id, "pts": pts, "stroke": ink,
                 "w": max(3, size // 8), "top": True} for pts in strokes]
    return out


MARK = {CONFIRMED: "ok", ELSEWHERE: "warn", NOT_FOUND: "bad"}


def _around_box(b: list[float], w: float, h: float) -> list[tuple[float, float]]:
    x0, y0, x1, y1 = b
    step = h + GAP
    return [(x0, y0 - step), (x0, y1 + GAP), (x1 + GAP, y0), (x0 - w - GAP, y0),
            (x1 - w, y0 - step), (x1 - w, y1 + GAP), (x1 + GAP, y1 - h), (x0 - w - GAP, y1 - h),
            # second ring, for crowded spots
            (x0, y0 - 2 * step), (x0, y1 + GAP + step), (x1 + GAP, y0 - step), (x1 + GAP, y1),
            (x0 - w - GAP, y0 - step), (x0 - w - GAP, y1), (x1 - w, y0 - 2 * step), (x1 - w, y1 + GAP + step)]


def _around_point(p: tuple[float, float], w: float, h: float) -> list[tuple[float, float]]:
    x, y = p
    return [(x - w / 2, y - h - 2 * GAP), (x - w / 2, y + 2 * GAP), (x + 2 * GAP, y - h / 2),
            (x - w - 2 * GAP, y - h / 2), (x - w / 2, y - h / 2)]


# ----------------------------------------------------------------- scene ----

def _ref(endpoint: object) -> dict:
    """Normalize a line endpoint or 'measures' value to {'item'} or {'line', 'after'}."""
    if isinstance(endpoint, str):
        return {"item": endpoint}
    if isinstance(endpoint, dict):
        return {k: endpoint.get(k) for k in ("item", "line", "after") if endpoint.get(k)}
    return {}


Ink = Callable[[float, float], bool]


def nearest_on_path(pts: list, target: tuple[float, float]) -> tuple[float, float]:
    """Closest point to ``target`` on a polyline, kept a little away from its two ends."""
    best, best_d = None, None
    last = len(pts) - 2
    for i, (a, b) in enumerate(zip(pts, pts[1:])):
        q = nearest_on_segment(a, b, target, 0.08 if i == 0 else 0.0, 0.92 if i == last else 1.0)
        d = _dist(q, target)
        if best_d is None or d < best_d:
            best, best_d = q, d
    return best


def _coverage(pts: list, ink: Ink, skip: list[list[float]]) -> float:
    """Share of a polyline that lies on drawn linework, ignoring the parts inside ``skip`` boxes."""
    hits = n = 0
    for a, b in zip(pts, pts[1:]):
        steps = max(1, int(_dist(a, b) // 8))
        for i in range(steps + 1):
            q = (a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps)
            if any(inside(q, box) for box in skip):
                continue
            n += 1
            hits += bool(ink(*q))
    return hits / n if n else 0.0


def route_leg(a: dict, b: dict, ink: Optional[Ink]) -> tuple[list, Optional[float]]:
    """Path between two nodes: straight, or the right-angled path that best follows the drawing.

    Pipes on a P&ID run horizontally and vertically, so one- and two-bend
    paths are tried and the one lying most on drawn linework wins. Returns the
    path and the share of it that lies on linework (None without ``ink``).
    """
    (ax, ay), (bx, by) = a["pt"], b["pt"]
    straight = [(ax, ay), (bx, by)]
    if ink is None:
        return straight, None
    paths = [straight]
    if abs(ax - bx) > 12 and abs(ay - by) > 12:
        paths += [[(ax, ay), (bx, ay), (bx, by)], [(ax, ay), (ax, by), (bx, by)]]
        for t in (0.25, 0.5, 0.75):
            mx, my = ax + (bx - ax) * t, ay + (by - ay) * t
            paths += [[(ax, ay), (mx, ay), (mx, by), (bx, by)], [(ax, ay), (ax, my), (bx, my), (bx, by)]]
    skip = [box for box in (a["box"], b["box"]) if box]
    scored = [(_coverage(path, ink, skip), -len(path), i) for i, path in enumerate(paths)]
    cover, _, i = max(scored)
    return paths[i], cover


def _stretch(route: dict, after: Optional[str]) -> Optional[list]:
    """The part of a routed line a tee or tap sits on: the leg just downstream of ``after``."""
    nodes, legs = route["nodes"], route["legs"]
    if not legs:
        return None
    if not after:
        return legs[0]
    k = next((i for i, n in enumerate(nodes[:-1]) if n["ref"] == after), None)
    if k is None:  # not on this line as drawn: anywhere along it
        return [legs[0][0]] + [p for leg in legs for p in leg[1:]]
    return legs[k]


def _route_lines(lines: list[dict], boxes: dict[str, list[float]], notes: list[str],
                 ink: Optional[Ink] = None) -> dict[str, dict]:
    """Route every line through its nodes: from, path items, to.

    A node is a boxed entity, or a tee on another line. A tee has no position
    of its own: it is put on the right stretch of the parent line, as close as
    possible to where the branch goes next, so parents are routed first.
    Returns {line id: {'nodes', 'legs', 'cover'}}; a leg is the path between
    two consecutive nodes.
    """
    pending: dict[str, list[dict]] = {}
    for line in lines:
        nodes = []
        ends = [("from", _ref(line.get("from")))]
        ends += [("path", {"item": p}) for p in line.get("path") or []]
        ends.append(("to", _ref(line.get("to"))))
        for role, ref in ends:
            if ref.get("item"):
                box = boxes.get(ref["item"])
                if box is None:
                    notes.append(f"line {line['id']}: '{ref['item']}' has no box, so it is left out of the drawn route")
                    continue
                nodes.append({"ref": ref["item"], "pt": centre(box), "box": box})
            elif ref.get("line"):
                nodes.append({"ref": None, "pt": None, "box": None, "tee": ref})
            else:
                notes.append(f"line {line['id']}: '{role}' is empty")
        pending[line["id"]] = nodes

    done: dict[str, dict] = {}
    force = False
    while pending:
        progressed = False
        for line_id in list(pending):
            nodes = pending[line_id]
            waiting = False
            for i, node in enumerate(nodes):
                tee = node.get("tee")
                if not tee or node["pt"] is not None:
                    continue
                parent = done.get(tee["line"])
                if parent is None and tee["line"] in pending:
                    if not force:
                        waiting = True
                        continue
                    # Two lines that tee into each other: use the parent's known points as they are.
                    known = [n for n in pending[tee["line"]] if n["pt"] is not None]
                    parent = {"nodes": known, "legs": [[x["pt"], y["pt"]] for x, y in zip(known, known[1:])]}
                stretch = _stretch(parent, tee.get("after")) if parent else None
                if stretch is None:
                    notes.append(f"line {line_id}: tee on '{tee['line']}' could not be placed")
                    continue
                others = [n["pt"] for n in (nodes[i + 1:] if i == 0 else reversed(nodes[:i]))
                          if n["pt"] is not None]
                mid = stretch[len(stretch) // 2 - 1], stretch[len(stretch) // 2]
                target = others[0] if others else ((mid[0][0] + mid[1][0]) / 2, (mid[0][1] + mid[1][1]) / 2)
                node["pt"] = nearest_on_path(stretch, target)
            if waiting:
                continue
            nodes = [n for n in nodes if n["pt"] is not None]
            routed = [route_leg(a, b, ink) for a, b in zip(nodes, nodes[1:])]
            lengths = [sum(_dist(p, q) for p, q in zip(path, path[1:])) for path, _ in routed]
            cover = None
            if ink is not None and sum(lengths) > 0:
                cover = sum(c * n for (_, c), n in zip(routed, lengths)) / sum(lengths)
            done[line_id] = {"nodes": nodes, "legs": [path for path, _ in routed], "cover": cover}
            del pending[line_id]
            progressed, force = True, False
        if not progressed:
            force = True
    return done


def _clip_path(pts: list, box_a: Optional[list[float]], box_b: Optional[list[float]]) -> list:
    """Cut the ends of a path that lie inside the boxes it starts and ends in."""
    pts = [tuple(p) for p in pts]
    for box in (box_a, box_b):
        if box:
            while len(pts) >= 2 and inside(pts[1], box):
                pts.pop(0)
            if len(pts) >= 2 and inside(pts[0], box):
                pts[0] = exit_point(box, pts[0], pts[1])
        pts.reverse()
    if len(pts) < 2 or sum(_dist(p, q) for p, q in zip(pts, pts[1:])) <= 2:
        return []
    return pts


def _arrow(mid: tuple[float, float], a: tuple[float, float], b: tuple[float, float],
           size: float) -> list[list[float]]:
    d = _dist(a, b) or 1.0
    ux, uy = (b[0] - a[0]) / d, (b[1] - a[1]) / d
    nx, ny = -uy, ux
    tip = (mid[0] + ux * size, mid[1] + uy * size)
    back = (mid[0] - ux * size * 0.7, mid[1] - uy * size * 0.7)
    return [[tip[0], tip[1]], [back[0] + nx * size * 0.75, back[1] + ny * size * 0.75],
            [back[0] - nx * size * 0.75, back[1] - ny * size * 0.75]]


def build_scene(extraction: dict, width: int, height: int, runs: Optional[list[dict]] = None,
                measure: Measure = default_measure, ink: Optional[Ink] = None) -> dict:
    """Build the overlay scene for one page extraction.

    ``runs`` are the page's text runs (normalized bboxes), or None when the
    page has no usable text; the text check is then skipped.

    By default every leg of a process line is one straight segment from the
    centre of one box to the centre of the next, so the drawing shows exactly
    the connectivity the extraction claims and nothing more. ``ink(x, y)``
    (whether the drawing has linework at a pixel) turns on route inference:
    each leg then takes the right-angled path lying most on drawn linework.
    """
    notes: list[str] = []
    shapes: list[dict] = []     # drawn in order
    top: list[dict] = []        # labels, drawn last
    items: dict[str, dict] = {}
    text = PageText(runs, width, height) if runs else None
    placer = Placer(width, height)

    def add_label(layer: str, item_id: str, label: str, spots_for, status: str = UNCHECKED) -> None:
        mark = MARK.get(status)
        w, h = label_size(label, measure, mark)
        x, y = placer.place(spots_for(w, h), w, h)
        top.extend(label_shapes(layer, item_id, label, x, y, measure, mark))

    # --- boxed entities -----------------------------------------------------
    boxes: dict[str, list[float]] = {}
    for layer in ITEM_LAYERS:
        for rec in extraction.get(layer) or []:
            box = px_box(rec.get("bbox"), width, height)
            if box is None:
                notes.append(f"{TITLE[layer].lower()} '{rec.get('id')}' has no bbox and is not drawn")
                continue
            boxes[rec["id"]] = box
            check = text.check(expected_text(layer, rec), box) if text else {"status": UNCHECKED}
            items[rec["id"]] = {"layer": layer, "label": item_label(layer, rec), "box": box,
                                "record": rec, "check": check}
    for layer in ITEM_LAYERS:  # a box far larger than its peers is probably a slip
        mine = [it for it in items.values() if it["layer"] == layer]
        if len(mine) >= 5:
            typical = median((it["box"][2] - it["box"][0]) * (it["box"][3] - it["box"][1]) for it in mine)
            for it in mine:
                b = it["box"]
                if (b[2] - b[0]) * (b[3] - b[1]) > 12 * typical:
                    it["check"]["box"] = "much larger than the other boxes of this kind"
    placer.hard += list(boxes.values())
    if text:
        placer.soft += [r["box"] for r in text.runs]

    # --- process lines ------------------------------------------------------
    lines = extraction.get("lines") or []
    routes = _route_lines(lines, boxes, notes, ink)
    colour = COLOUR["lines"]
    drawn: dict[str, list[list]] = {}
    for line in lines:
        route = routes.get(line["id"], {"nodes": [], "legs": [], "cover": None})
        nodes = route["nodes"]
        paths = [path for path in (_clip_path(leg, a["box"], b["box"])
                                   for leg, a, b in zip(route["legs"], nodes, nodes[1:])) if path]
        drawn[line["id"]] = paths
        shown = line.get("flow_direction", "shown") != "inferred"
        for path in paths:
            shapes.append({"t": "line", "layer": "lines", "id": line["id"], "pts": [list(p) for p in path],
                           "stroke": colour, "w": LINE_W, "alpha": 0.6})
            p, q = max(zip(path, path[1:]), key=lambda seg: _dist(*seg))
            if _dist(p, q) > 70:
                mid = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
                shapes.append({"t": "poly", "layer": "lines", "id": line["id"], "pts": _arrow(mid, p, q, 18),
                               "stroke": colour, "w": 3, "fill": colour if shown else "#ffffff"})
        for node in nodes:
            if node.get("tee"):
                shapes.append({"t": "circle", "layer": "lines", "id": line["id"], "c": list(node["pt"]),
                               "r": 9, "fill": colour})
        number = line.get("line_number")
        check = {"status": UNCHECKED}
        if text and number:
            printed = text.find(number)
            check = {"expected": number, "status": CONFIRMED if printed else NOT_FOUND}
            if not printed:
                check["missing"] = [number]
            for r in printed:  # frame the printed line number in the line colour
                shapes.append({"t": "rect", "layer": "lines", "id": line["id"], "box": grow(r["box"], 3),
                               "stroke": colour, "w": 2})
        if route["cover"] is not None:
            check["on_linework"] = round(route["cover"], 2)
        pts = [pt for path in paths for pt in path] or [n["pt"] for n in nodes]
        items[line["id"]] = {
            "layer": "lines", "label": _clip(number or line["id"]), "record": line, "check": check,
            "box": [min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts),
                    max(p[1] for p in pts)] if pts else None}
        if not pts:
            notes.append(f"line {line['id']}: no route could be drawn")

    # --- signals ------------------------------------------------------------
    colour = COLOUR["signals"]
    for i, sig in enumerate(extraction.get("signals") or [], 1):
        sid = f"signal {i}"
        a, b = boxes.get(sig.get("from")), boxes.get(sig.get("to"))
        box = None
        if a is None or b is None:
            notes.append(f"signal {sig.get('from')} -> {sig.get('to')}: an end has no box, so it is not drawn")
        else:
            p = exit_point(a, centre(a), centre(b))
            q = exit_point(b, centre(b), centre(a))
            if _dist(p, q) > 2 and not inside(centre(b), a):
                shapes.append({"t": "line", "layer": "signals", "id": sid, "pts": [list(p), list(q)],
                               "stroke": colour, "w": SIGNAL_W})
                if _dist(p, q) > 40:
                    mid = (p[0] + (q[0] - p[0]) * 0.6, p[1] + (q[1] - p[1]) * 0.6)
                    shapes.append({"t": "poly", "layer": "signals", "id": sid, "pts": _arrow(mid, p, q, 11),
                                   "stroke": colour, "w": 1, "fill": colour})
            box = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
        items[sid] = {"layer": "signals", "label": f"{sig.get('from')} -> {sig.get('to')}", "box": box,
                      "record": sig, "check": {"status": UNCHECKED}}

    # --- where each instrument measures ------------------------------------
    colour = COLOUR["measures"]
    for inst in extraction.get("instruments") or []:
        ref, a = _ref(inst.get("measures")), boxes.get(inst.get("id"))
        if not ref or a is None:
            continue
        target = None
        if ref.get("item"):
            b = boxes.get(ref["item"])
            if b is not None and not inside(centre(a), b) and not inside(centre(b), a):
                target = exit_point(b, centre(b), centre(a))
        else:
            stretch = _stretch(routes[ref["line"]], ref.get("after")) if ref["line"] in routes else None
            if stretch:
                target = nearest_on_path(stretch, centre(a))
        if target is None:
            continue
        mid = f"{inst['id']} measures"
        # The line may pass through the instrument's own box: then the tap point
        # is drawn without a pointer, but it is still drawn.
        p = exit_point(a, centre(a), target) if not inside(target, a) else target
        if _dist(p, target) > 2:
            shapes.append({"t": "line", "layer": "measures", "id": mid, "pts": [list(p), list(target)],
                           "stroke": colour, "w": MEASURE_W, "dash": [3, 7]})
        shapes.append({"t": "circle", "layer": "measures", "id": mid, "c": list(target), "r": 6, "fill": colour})
        where = ref.get("item") or f"line {ref['line']}" + (f" after {ref['after']}" if ref.get("after") else "")
        items[mid] = {"layer": "measures", "label": f"{inst['id']} measures {where}",
                      "box": [min(p[0], target[0]), min(p[1], target[1]), max(p[0], target[0]),
                              max(p[1], target[1])],
                      "record": {"instrument": inst["id"], "measures": inst.get("measures")},
                      "check": {"status": UNCHECKED}}

    # --- entity boxes (above the links) -------------------------------------
    for item_id, it in items.items():
        layer = it["layer"]
        if layer not in ITEM_LAYERS:
            continue
        box, colour = it["box"], COLOUR[layer]
        location = str(it["record"].get("location") or "").lower() if layer == "instruments" else ""
        dash = [12, 7] if location not in ("", "field", "sis") else None
        shapes.append({"t": "rect", "layer": layer, "id": item_id, "box": box, "stroke": colour,
                       "w": BOX_W, "fill": colour, "alpha": 0.1, "dash": dash})
        if location == "sis":  # safety system: double outline
            shapes.append({"t": "rect", "layer": layer, "id": item_id, "box": grow(box, 8),
                           "stroke": colour, "w": 2})
        at = it["check"].get("at")
        if at:  # the tag is printed away from the symbol: point at it
            shapes.append({"t": "rect", "layer": layer, "id": item_id, "box": grow(at, 3),
                           "stroke": colour, "w": 2, "dash": [6, 5]})
            p = exit_point(box, centre(box), centre(at))
            q = exit_point(grow(at, 3), centre(at), centre(box))
            if _dist(p, q) > 2 and not inside(centre(at), box):
                shapes.append({"t": "line", "layer": layer, "id": item_id, "pts": [list(p), list(q)],
                               "stroke": colour, "w": 2, "dash": [6, 5]})

    # --- printed tags the extraction never mentions -------------------------
    if text:
        known = "|".join(alnum(s) for s in _strings(extraction))
        colour = COLOUR["unclaimed"]
        for i, u in enumerate(sorted(text.unclaimed(list(boxes.values()), known),
                                     key=lambda u: (round(u["box"][1] / 200), u["box"][0])), 1):
            uid = f"text {i}"
            shapes.append({"t": "rect", "layer": "unclaimed", "id": uid, "box": grow(u["box"], 5),
                           "stroke": colour, "w": 3, "fill": "#ffd400", "alpha": 0.35})
            items[uid] = {"layer": "unclaimed", "label": u["text"], "box": grow(u["box"], 5),
                          "record": {"printed_text": u["text"]}, "check": {"status": UNCHECKED}}

    # --- labels -------------------------------------------------------------
    for layer in ("equipment", "off_page_connectors", "boundaries", "components", "instruments"):
        for item_id, it in items.items():
            if it["layer"] == layer:
                add_label(layer, item_id, it["label"], lambda w, h, b=it["box"]: _around_box(b, w, h),
                          it["check"]["status"])
    for line in lines:
        segs = [seg for path in drawn[line["id"]] for seg in zip(path, path[1:])]
        anchor = None
        if segs:
            p, q = max(segs, key=lambda seg: _dist(*seg))
            anchor = (p[0] + (q[0] - p[0]) * 0.35, p[1] + (q[1] - p[1]) * 0.35)
        elif routes[line["id"]]["nodes"]:
            anchor = routes[line["id"]]["nodes"][0]["pt"]
        if anchor:
            add_label("lines", line["id"], items[line["id"]]["label"],
                      lambda w, h, a=anchor: _around_point(a, w, h), items[line["id"]]["check"]["status"])

    counts = {k: sum(1 for it in items.values() if it["layer"] == k) for k, _, _ in LAYERS}
    return {
        "width": width, "height": height, "font": FONT,
        "layers": [{"key": k, "title": t, "colour": c, "count": counts[k]} for k, t, c in LAYERS],
        "shapes": shapes + top, "items": items, "notes": notes, "text_checked": text is not None,
        "routed": ink is not None,
    }


def line_mode(scene: dict) -> str:
    """One sentence on how process lines are drawn in this scene."""
    if scene.get("routed"):
        return ("Process lines: route inferred along drawn linework where it can be found, "
                "otherwise straight between boxes.")
    return ("Process lines: straight from box centre to box centre. They show the connectivity "
            "extracted, not the pipe route.")


def legend_shapes(scene: dict, title: str, measure: Measure = default_measure) -> tuple[list[dict], int]:
    """A legend strip to draw under the page. Returns its shapes and its height in pixels."""
    size, row, x0 = 40, 78, 60
    top_y = scene["height"]
    grey = "#333333"
    out: list[dict] = []

    def text(x: float, y: float, s: str, colour: str = grey) -> float:
        out.append({"t": "text", "layer": "legend", "id": None, "x": x, "y": y + size * 0.35, "text": s,
                    "size": size, "colour": colour})
        return x + measure(s, size)

    y = top_y + row * 0.75
    text(x0, y, title)
    y += row
    x = x0
    for layer in scene["layers"]:
        key, colour = layer["key"], layer["colour"]
        if not layer["count"]:
            continue
        if key in ITEM_LAYERS or key == "unclaimed":
            out.append({"t": "rect", "layer": "legend", "id": None, "box": [x, y - 20, x + 56, y + 20],
                        "stroke": colour, "w": BOX_W, "fill": "#ffd400" if key == "unclaimed" else colour,
                        "alpha": 0.35 if key == "unclaimed" else 0.1})
        else:
            w, dash = {"lines": (LINE_W, None), "signals": (SIGNAL_W, None),
                       "measures": (MEASURE_W + 1, [3, 7])}[key]
            out.append({"t": "line", "layer": "legend", "id": None, "pts": [[x, y], [x + 56, y]],
                        "stroke": colour, "w": w, "dash": dash})
        x = text(x + 72, y, f"{layer['title']} ({layer['count']})") + 70
    y += row
    x = x0
    if scene["text_checked"]:
        for mark, meaning in (("ok", "printed text matches"),
                              ("warn", "text is printed outside the box (dashed pointer)"),
                              ("bad", "text is not printed on the page")):
            w, h = label_size("TAG", measure, mark, size)
            out.extend(label_shapes("legend", None, "TAG", x, y - h / 2, measure, mark, size, grey))
            x = text(x + w + 16, y, meaning) + 70
        y += row
    text(x0, y, "Instrument outline: solid = field, dashed = control system or panel, double = safety system."
                "   Line arrow: filled = flow direction drawn, hollow = inferred.   Dot = tee.")
    y += row
    text(x0, y, line_mode(scene))
    return out, int(y + row * 0.75 - top_y)


def problems(scene: dict) -> list[tuple[str, dict]]:
    """Entities a reviewer should look at first."""
    out = []
    for item_id, it in scene["items"].items():
        if (it["check"]["status"] in (ELSEWHERE, NOT_FOUND) or it["check"].get("box")
                or it["layer"] == "unclaimed"):
            out.append((item_id, it))
    return out
