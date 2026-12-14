"""Read a MaintainX procedure PDF export and turn it into an NVAMP work instruction draft.

MaintainX exports every procedure with the same layout, which this module relies on:
  * a coloured bar at the top of each page holding the procedure name and its number ("#2198075");
  * 18 pt / 14 pt bold section headings ("Responsibilities", "WORK INSTRUCTION - STEPS", "MAINTENANCE");
  * one rounded box per procedure field. The first black line is the field's name, grey lines are its
    description, and the field's kind shows in what the box holds: square tick boxes (checklist),
    round buttons (multiple choice), a filled input (text / number), a large empty area (photo or file),
    Pass / Flag / Fail or Yes / No / N/A buttons (inspection), pictures and blue links;
  * a grey 6 pt footer ("Generated for …", "Page 1 of 2").

parse() returns the structure; to_wi() maps it to NVAMP fields: title, description, safety and steps,
with photos attached to the step they belong to.
"""
from __future__ import annotations

import base64
import io
import re
from dataclasses import dataclass, field

from pdfminer.high_level import extract_pages
from pdfminer.layout import LAParams, LTChar, LTCurve, LTImage, LTLine, LTRect, LTTextContainer, LTTextLine

HEADER_BOTTOM = 40  # page header bar
FOOTER_TOP = 800  # page footer
GREY = (0.4039, 0.4706, 0.5333)
BLUE = (0.0941, 0.5294, 0.9882)


def _col(c) -> tuple:
    if isinstance(c, (list, tuple)) and len(c) == 3:
        return tuple(round(float(x), 2) for x in c)
    if isinstance(c, (int, float)):
        v = round(float(c), 2)
        return (v, v, v)
    return (0.0, 0.0, 0.0)


def _near(a, b, tol=0.03):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


@dataclass
class Line:
    page: int
    top: float
    bottom: float
    x0: float
    x1: float
    size: float
    bold: bool
    color: tuple
    text: str

    @property
    def grey(self):
        return _near(self.color, GREY)

    @property
    def blue(self):
        return _near(self.color, BLUE)


@dataclass
class Shape:
    page: int
    top: float
    bottom: float
    x0: float
    x1: float
    stroke: bool
    fill: bool
    pts: int

    @property
    def w(self):
        return self.x1 - self.x0

    @property
    def h(self):
        return self.bottom - self.top


@dataclass
class Img:
    page: int
    top: float
    x0: float
    name: str
    w: float
    h: float


@dataclass
class Box:
    page: int
    top: float
    bottom: float
    x0: float
    x1: float
    lines: list = field(default_factory=list)
    marks: list = field(default_factory=list)  # (top, "check" | "radio")
    inner: list = field(default_factory=list)  # Shape inside the box (inputs, upload areas, buttons)
    images: list = field(default_factory=list)


def _page_items(path_or_file):
    """Yield (page_no, height, lines, shapes, images) for every page."""
    for pno, page in enumerate(extract_pages(path_or_file, laparams=LAParams(line_margin=0.2))):
        H = page.height
        lines, shapes, imgs = [], [], []

        def visit(o):
            if isinstance(o, LTTextContainer):
                for ln in o:
                    if not isinstance(ln, LTTextLine):
                        continue
                    chars = [c for c in ln if isinstance(c, LTChar)]
                    txt = ln.get_text().strip()
                    if not chars or not txt:
                        continue
                    c0 = chars[0]
                    lines.append(Line(pno, H - ln.y1, H - ln.y0, ln.x0, ln.x1, round(c0.size, 1),
                                      "bold" in c0.fontname.lower(), _col(getattr(c0.graphicstate, "ncolor", None)), txt))
                return
            if isinstance(o, LTImage):
                imgs.append(Img(pno, H - o.y1, o.x0, o.name, o.width, o.height))
                return
            if isinstance(o, LTCurve) and not isinstance(o, LTLine):
                if o.width > 3 and o.height > 3:
                    shapes.append(Shape(pno, H - o.y1, H - o.y0, o.x0, o.x1, bool(o.stroke), bool(o.fill),
                                        len(getattr(o, "pts", []) or [])))
                return
            try:
                for c in o:
                    visit(c)
            except TypeError:
                pass

        for el in page:
            visit(el)
        yield pno, H, lines, shapes, imgs


def _clean(s: str) -> str:
    s = s.replace("ﬁ", "fi").replace("ﬂ", "fl").replace(" ", " ")
    return re.sub(r"\s+", " ", s).strip()


def _join(lines) -> str:
    out = ""
    prev_blue = False
    for ln in lines:
        t = _clean(ln.text)
        if not out:
            out = t
        elif (ln.blue and prev_blue) or re.search(r"https?://\S*[?&=/#]$", out):
            out += t  # a link wrapped over two lines
        elif out.endswith("-") and not out.endswith(" -") and re.search(r"[A-Za-z0-9]-$", out):
            out += t  # word broken across lines ("NVR-" + "SOR-F-03")
        else:
            out += " " + t
        prev_blue = ln.blue
    return out.strip()


def parse(src) -> dict:
    """Read the PDF (path or binary file object) into header, sections and field boxes in reading order."""
    title = number = None
    exported = None
    flow = []  # ("heading", Line) | ("text", [Line]) | ("box", Box)
    for pno, H, lines, shapes, imgs in _page_items(src):
        head = [l for l in lines if l.top < HEADER_BOTTOM]
        for l in head:
            m = re.fullmatch(r"#\s*(\d+)", l.text.strip())
            if m:
                number = number or m.group(1)
            elif title is None:
                title = _clean(l.text)
        for l in lines:
            m = re.search(r"Exported by .* on (\d{1,2})/(\d{1,2})/(\d{4})", l.text)
            if m and not exported:
                exported = f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
        body = [l for l in lines if HEADER_BOTTOM <= l.top < FOOTER_TOP and l.size > 7]
        shp = [s for s in shapes if HEADER_BOTTOM <= s.top < FOOTER_TOP]
        img = [i for i in imgs if HEADER_BOTTOM <= i.top < FOOTER_TOP]

        # field boxes: large stroked outlines that are not inside another large outline
        big = [s for s in shp if s.stroke and not s.fill and s.w >= 400 and s.h >= 20]
        big.sort(key=lambda s: (s.top, s.x0))
        boxes = []
        for s in big:
            if any(b.x0 - 1 <= s.x0 and s.x1 <= b.x1 + 1 and b.top - 1 <= s.top and s.bottom <= b.bottom + 1 for b in boxes):
                continue
            boxes.append(Box(pno, s.top, s.bottom, s.x0, s.x1))

        def owner(top, x0):
            for b in boxes:
                if b.top - 2 <= top <= b.bottom + 2 and b.x0 - 2 <= x0 <= b.x1 + 2:
                    return b
            return None

        seen_marks = set()
        for s in shp:
            if s in big and owner(s.top, s.x0) and any(b.top == s.top and b.x0 == s.x0 for b in boxes):
                continue
            b = owner(s.top + 1, s.x0 + 1)
            if not b:
                continue
            if 6 <= s.w <= 12 and 6 <= s.h <= 12:
                key = (round(s.top), round(s.x0))
                if key in seen_marks:
                    continue
                seen_marks.add(key)
                b.marks.append((s.top, "radio" if s.pts >= 30 else "check"))
            elif not (b.top == s.top and b.x0 == s.x0):
                b.inner.append(s)
        for i in img:
            b = owner(i.top, i.x0)
            if b:
                b.images.append(i)
            elif i.w >= 40 and i.h >= 40:
                flow.append(("image", i))
        for l in body:
            b = owner(l.top, l.x0)
            if b:
                b.lines.append(l)
            elif l.bold and l.size >= 13.5:
                flow.append(("heading", l))
            else:
                flow.append(("text", l))
        flow.extend(("box", b) for b in boxes)

    def key(item):
        kind, o = item
        return (o.page, o.top, 0 if kind == "heading" else 1)

    flow.sort(key=key)
    # merge consecutive free text lines into paragraphs; drop empty boxes
    out = []
    for kind, o in flow:
        if kind == "text" and out and out[-1][0] == "text" and out[-1][1][-1].page == o.page and o.top - out[-1][1][-1].bottom < 10:
            out[-1][1].append(o)
        elif kind == "text":
            out.append(("text", [o]))
        else:
            out.append((kind, o))
    return {"title": title or "", "number": number, "exported": exported, "flow": out}


# ----------------------------------------------------------------------------- box → field
def _field(b: Box) -> dict:
    """Describe one box as a procedure field."""
    lines = sorted(b.lines, key=lambda l: (l.top, l.x0))
    marks = sorted(b.marks)
    mark_tops = [t for t, _ in marks]
    btns = [l for l in lines if l.bold and l.size <= 10.5]
    btn_text = [_clean(l.text) for l in btns]
    lines = [l for l in lines if l not in btns]
    link_lines = [l for l in lines if l.blue]
    lines = [l for l in lines if not l.blue]

    def mark_at(l):
        for t, k in marks:
            if abs(t - l.top) <= 4:
                return k
        return None

    title_l, desc_l, items = [], [], []  # items: [kind, [lines]]
    for l in lines:
        k = mark_at(l)
        if k:
            items.append([k, [l]])
        elif items and not l.grey and l.top - items[-1][1][-1].bottom < 8:
            items[-1][1].append(l)  # wrapped item text
        elif l.grey:
            desc_l.append(l)
        elif not items and not desc_l:
            title_l.append(l)
        elif items:
            items.append(["text", [l]])
        else:
            desc_l.append(l)
    links = []
    for l in sorted(link_lines, key=lambda l: l.top):
        if links and l.top - links[-1][-1].bottom < 6:
            links[-1].append(l)
        else:
            links.append([l])
    links = ["".join(_clean(x.text) for x in grp) for grp in links]

    inp = [s for s in b.inner if s.fill and s.h >= 25 and s.w >= 150]
    area = [s for s in b.inner if s.stroke and not s.fill and s.h >= 60 and s.w >= 400]
    if any(t in ("Pass", "Flag", "Fail") for t in btn_text):
        kind = "inspection"
    elif any(t in ("Yes", "No", "N/A") for t in btn_text):
        kind = "yesno"
    elif any(k == "radio" for k, _ in items):
        kind = "choice"
    elif any(k == "check" for k, _ in items):
        kind = "checklist"
    elif area:
        kind = "photo"
    elif len(inp) >= 2 and all(s.w < 300 for s in inp):
        kind = "date"
    elif inp:
        kind = "input"
    else:
        kind = "text"
    name = _join(title_l)
    required = name.endswith("*")
    name = name.rstrip("*").strip()
    return {"kind": kind, "name": name, "required": required, "desc": _join(desc_l),
            "items": [{"kind": k, "text": _join(ls)} for k, ls in items],
            "links": links, "images": [i.name for i in sorted(b.images, key=lambda i: (i.top, i.x0))],
            "page": b.page}


# ----------------------------------------------------------------------------- mapping to an NVAMP WI
INFO_RE = re.compile(r"responsib|material|tools?\b|equipment needed|(spare )?parts? (needed|required|list)|reference|appendix|"
                     r"definition|objective|scope|purpose|related document|abbreviation|glossary|revision", re.I)
SAFETY_RE = re.compile(r"safety|precaution|hazard|\bppe\b|warning|danger", re.I)
BOX_INFO_RE = re.compile(r"^((tools?|materials?|equipment|spare parts?|parts?|consumables?)( and \w+)?( required| needed| list)?|references?|related documents?)$", re.I)
GENERIC_STEPS_RE = re.compile(r"^(work instruction|procedure|instructions?|steps?)([\s\-–:]+(steps?|procedure))?$", re.I)
BOILER_RE = re.compile(r"\s*(please )?tick (each|the) box(es)? (after|once|when) (you )?(complete|completing|done)( the)?( task)?\.?\s*", re.I)
CODE_RE = re.compile(r"^\s*([A-Z]{2,6}\s*WI\s*\d+[A-Z]?)\s*[-–:]\s*", re.I)


def _label(s: str) -> str:
    s = s.strip().rstrip(":").strip()
    return s[:1].upper() + s[1:].lower() if s.isupper() and len(s) > 3 else s


def _sentence(s: str) -> str:
    s = s.strip()
    return s if not s or s[-1] in ".!?:)" else s + "."


def to_wi(parsed: dict) -> dict:
    full_title = parsed["title"]
    m = CODE_RE.match(full_title)
    code = re.sub(r"\s+", " ", m.group(1)).upper() if m else None
    title = CODE_RE.sub("", full_title).strip() or full_title

    intro, info, safety, steps = [], [], [], []
    dropped_images = []
    section = None  # current heading text
    sec_pending = None  # heading to put above the next step

    def kind_of_section(h):
        if h is None:
            return "steps"
        if SAFETY_RE.search(h):
            return "safety"
        if INFO_RE.search(h):
            return "info"
        return "steps"

    def add_step(text, images=(), sec=None, note=None):
        nonlocal sec_pending
        st = {"t": text.strip(), "images": list(images)}
        head = sec or sec_pending
        if sec and sec_pending and sec_pending.lower() != sec.lower():
            head = f"{sec_pending} · {sec}"
        if head:
            st["sec"] = head
            if note:
                st["note"] = note
        sec_pending = None
        steps.append(st)

    for kind, o in parsed["flow"]:
        if kind == "heading":
            section = _clean(o.text)
            sk = kind_of_section(section)
            if sk == "steps" and not GENERIC_STEPS_RE.match(section):
                sec_pending = _label(section)
            continue
        sk = kind_of_section(section)
        if kind == "text":
            txt = _join(o)
            if section is None:
                intro.append(txt)
            elif sk == "info":
                info.append((_label(section), None, txt))
            elif sk == "safety":
                safety.append(txt)
            else:
                add_step(txt)
            continue
        if kind == "image":
            (steps[-1]["images"].append(o.name) if steps else dropped_images.append(o.name))
            continue
        f = _field(o)
        name, desc = f["name"], BOILER_RE.sub(" ", f["desc"]).strip()
        texts = [it["text"] for it in f["items"]]
        box_kind = sk
        if sk == "steps" and SAFETY_RE.search(name or ""):
            box_kind = "safety"
        elif sk == "steps" and BOX_INFO_RE.match(_label(name or "")):
            box_kind, section_label = "info", _label(name)
        if box_kind == "info":
            lines = ([name] if name else []) + ([desc] if desc else []) + texts + f["links"]
            if sk == "info":
                info.append((_label(section or name), name if section else None, lines))
            else:  # e.g. a "Tools required" box among the steps
                info.append((section_label, None, texts + f["links"] + ([desc] if desc else [])))
            dropped_images += f["images"]
            continue
        if box_kind == "safety":
            safety.append("\n".join(x for x in ([desc] if desc else []) + [f"• {t}" for t in texts] + f["links"] if x)
                          if (desc or texts) else name)
            dropped_images += f["images"]
            continue
        links = " ".join(f["links"])
        k = f["kind"]
        step_name = re.sub(r"^step\s*\d+\s*[-–:.]\s*", "", name, flags=re.I) if name else ""
        if k == "checklist":
            first = True
            for it in f["items"]:
                add_step(it["text"], f["images"] if first else (), sec=_label(name) if first and name else None,
                         note=(desc or None) if first else None)
                first = False
            if links:
                steps[-1]["t"] += " " + links
        elif k == "choice":
            opts = " / ".join(texts)
            body = _sentence(desc or step_name) if desc else ""
            add_step(f"{step_name}: {body + ' ' if body else ''}Record the result ({opts}).".replace(": Record", ": record")
                     if step_name else f"{body} Record the result ({opts}).", f["images"])
        elif k in ("inspection", "yesno"):
            res = "Pass / Flag / Fail" if k == "inspection" else "Yes / No / N/A"
            add_step(f"{step_name}: {_sentence(desc) + ' ' if desc else ''}Record {res}.", f["images"])
        elif k == "photo":
            add_step(f"Take a photo: {step_name}" + (f". {_sentence(desc)}" if desc else "."), f["images"])
        elif k == "date":
            add_step(f"Record the {step_name[:1].lower() + step_name[1:] if step_name else 'date and time'}.", f["images"])
        elif k == "input":
            add_step(f"Record the {step_name[:1].lower() + step_name[1:]}" + (f". {_sentence(desc)}" if desc else "."), f["images"])
        else:  # instruction text, often with pictures
            t = step_name
            if desc:
                t = f"{_sentence(t)} {desc}" if t else desc
            if texts:
                t += " " + " ".join(texts)
            if links:
                t += " " + links
            if t or f["images"]:
                add_step(t or "See photo.", f["images"])

    # description: intro paragraphs, then each information section as a labelled list
    desc_parts = []
    if intro:
        desc_parts.append("\n".join(intro))
    by_sec: dict = {}
    for sec, sub, payload in info:
        by_sec.setdefault(sec, [])
        if isinstance(payload, list):
            if sub and len(payload) > 1:
                by_sec[sec].append(f"{payload[0].rstrip(':')}: " + "; ".join(p for p in payload[1:]))
            else:
                by_sec[sec].extend(payload)
        else:
            by_sec[sec].append(payload)
    for sec, items in by_sec.items():
        desc_parts.append(sec + ":\n" + "\n".join(f"• {x}" for x in items if x))
    kind = "Both"
    blob = (title + " " + " ".join(s["t"] for s in steps)).lower()
    if re.search(r"preventive|\bpm\b|checklist|inspection|calibrat|lubricat|routine", title, re.I):
        kind = "PM"
    elif re.search(r"replac|repair|troubleshoot|corrective|breakdown|fault", title, re.I):
        kind = "CM"
    return {
        "title": title, "code": code, "mxNumber": parsed.get("number"), "exported": parsed.get("exported"),
        "kind": kind, "description": "\n\n".join(desc_parts).strip(), "safety": "\n".join(safety).strip(),
        "steps": steps, "droppedImages": dropped_images,
    }


def extract_images(src, names: set, max_side=1600) -> dict:
    """Return {name: (bytes, mime)} for the named pictures, re-encoded as JPEG (PNG if transparent)."""
    from PIL import Image
    from pypdf import PdfReader

    out = {}
    r = PdfReader(src)
    for p in r.pages:
        try:
            ims = p.images
        except Exception:
            continue
        for im in ims:
            n = re.sub(r"\.[a-z0-9]+$", "", im.name.lstrip("/"), flags=re.I)
            if n not in names or n in out:
                continue
            try:
                pic = im.image
                pic.thumbnail((max_side, max_side))
                buf = io.BytesIO()
                if pic.mode in ("RGBA", "LA", "P"):
                    bg = Image.new("RGB", pic.size, (255, 255, 255))
                    bg.paste(pic.convert("RGBA"), mask=pic.convert("RGBA").split()[-1])
                    pic = bg
                pic.convert("RGB").save(buf, "JPEG", quality=85)
                out[n] = (buf.getvalue(), "image/jpeg")
            except Exception:
                continue
    return out


def convert(data: bytes) -> dict:
    """PDF bytes → WI draft with pictures as base64 JPEG, each referenced by index from its step."""
    parsed = parse(io.BytesIO(data))
    if not parsed["title"] or not parsed["flow"]:
        return {"ok": False, "reason": "This PDF doesn't look like a MaintainX procedure export."}
    wi = to_wi(parsed)
    names = {n for s in wi["steps"] for n in s["images"]}
    pics = extract_images(io.BytesIO(data), names) if names else {}
    order, images = {}, []
    for s in wi["steps"]:
        idx = []
        for n in s["images"]:
            if n in pics:
                if n not in order:
                    order[n] = len(images)
                    b, mime = pics[n]
                    images.append({"mime": mime, "data": base64.b64encode(b).decode()})
                idx.append(order[n])
        s["images"] = idx
    wi["images"] = images
    wi["droppedImages"] = len(wi["droppedImages"])
    wi["ok"] = True
    return wi
