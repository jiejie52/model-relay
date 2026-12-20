from __future__ import annotations

import hashlib
import io
import math
import mimetypes
import os
import posixpath
import re
import zipfile
from typing import Any

from lxml import etree

from app.materials.data_plane.naming import format_source_ref
from app.materials.data_plane.parsing.base import DerivedVisualPayload, ParsedDocumentResult
from app.materials.data_plane.parsing.chart_renderer import (
    bytes_sha256,
    image_dimensions_or_normalize,
    render_chart_png,
)
from app.materials.data_plane.parsing.integrity import (
    DEFAULT_MAX_UNCOMPRESSED_BYTES,
    MAX_ZIP_ENTRY_BYTES,
    ParseValidationError,
    build_head_tail_previews,
    compute_ir_integrity,
    normalize_zip_part_name,
    read_zip_member_bounded,
    validate_docx_archive,
)

PARSER_VERSION = "docx-ir/1.4"

NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "v": "urn:schemas-microsoft-com:vml",
    "o": "urn:schemas-microsoft-com:office:office",
    "w14": "http://schemas.microsoft.com/office/word/2010/wordml",
    "rels": "http://schemas.openxmlformats.org/package/2006/relationships",
}

REL_NS = NS["rels"]
W = "{%s}" % NS["w"]
R = "{%s}" % NS["r"]
M = "{%s}" % NS["m"]
W14 = "{%s}" % NS["w14"]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in str(tag) else str(tag)


def _safe_xml(data: bytes, *, error_sink: list[dict[str, Any]] | None = None, part: str = "") -> etree._Element:
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        recover=True,
        huge_tree=False,
        load_dtd=False,
    )
    root = etree.fromstring(data, parser=parser)
    if error_sink is not None and len(parser.error_log) > 0:
        error_sink.append(
            {
                "code": "XML_RECOVERED_PARSE",
                "part": part,
                "error_count": len(parser.error_log),
            }
        )
    return root


def _iter_block_elements(container: etree._Element) -> list[etree._Element]:
    """Walk container children while transparently unwrapping <w:sdt>/<w:sdtContent> content controls."""
    out: list[etree._Element] = []
    for child in list(container):
        ln = _local(child.tag)
        if ln == "sdt":
            sdt_content = child.find("w:sdtContent", NS)
            if sdt_content is not None:
                out.extend(_iter_block_elements(sdt_content))
            else:
                out.extend(_iter_block_elements(child))
        elif ln in {"p", "tbl", "sectPr"}:
            out.append(child)
    return out


def _iter_table_children(container: etree._Element, target_local: str) -> list[etree._Element]:
    """Unwrap <w:sdt>/<w:sdtContent> and <w:ins> wrappers when walking table rows or cells."""
    out: list[etree._Element] = []
    for child in list(container):
        ln = _local(child.tag)
        if ln == "sdt":
            sdt_content = child.find("w:sdtContent", NS)
            out.extend(_iter_table_children(sdt_content if sdt_content is not None else child, target_local))
        elif ln == "ins":
            out.extend(_iter_table_children(child, target_local))
        elif ln == target_local:
            out.append(child)
    return out


def _iter_paragraph_inline_elements(
    container: etree._Element,
    *,
    track_changes: dict[str, int],
    include_deleted: bool = False,
) -> list[etree._Element]:
    """Walk paragraph children unwrapping <w:sdt>/<w:sdtContent> and accepting <w:ins>."""
    out: list[etree._Element] = []
    for child in list(container):
        ln = _local(child.tag)
        if ln == "sdt":
            sdt_content = child.find("w:sdtContent", NS)
            out.extend(
                _iter_paragraph_inline_elements(
                    sdt_content if sdt_content is not None else child,
                    track_changes=track_changes,
                    include_deleted=include_deleted,
                )
            )
        elif ln == "ins":
            track_changes["insertions"] += 1
            out.extend(
                _iter_paragraph_inline_elements(
                    child,
                    track_changes=track_changes,
                    include_deleted=include_deleted,
                )
            )
        elif ln == "del":
            track_changes["deletions"] += 1
            if include_deleted:
                out.append(child)
            continue
        else:
            out.append(child)
    return out


def _text_content(elem: etree._Element | None) -> str:
    if elem is None:
        return ""
    parts: list[str] = []
    for node in elem.iter():
        ln = _local(node.tag)
        if ln == "del":
            continue
        if node.tag in {W + "t", M + "t"} and node.text:
            parts.append(node.text)
    return "".join(parts)


def _paragraph_text_with_breaks(p: etree._Element | None) -> str:
    if p is None:
        return ""
    out: list[str] = []

    def walk(node: etree._Element) -> None:
        ln = _local(node.tag)
        if ln == "del":
            return
        if node.tag in {W + "t", M + "t"}:
            if node.text:
                out.append(node.text)
            return
        if ln == "tab":
            out.append("\t")
            return
        if ln in {"br", "cr"}:
            out.append("\n")
            return
        for ch in node:
            walk(ch)

    walk(p)
    return "".join(out)


def _norm_part(source_part: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    return posixpath.normpath(posixpath.join(posixpath.dirname(source_part), target))


def _rels_path(part: str) -> str:
    return posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")


def _markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    padded = [r + [""] * (width - len(r)) for r in rows]

    def esc(val: Any) -> str:
        return str(val or "").replace("|", "\\|").replace("\n", "<br>")

    out = ["| " + " | ".join(esc(x) for x in padded[0]) + " |"]
    out.append("| " + " | ".join("---" for _ in range(width)) + " |")
    out.extend("| " + " | ".join(esc(x) for x in row) + " |" for row in padded[1:])
    return "\n".join(out)


def _linear_math(elem: etree._Element) -> str:
    sup_map = str.maketrans("0123456789+-=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ")
    sub_map = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")

    def as_sup(v: str) -> str:
        v = (v or "").strip()
        if v and all(ch in "0123456789+-=()n" for ch in v):
            return v.translate(sup_map)
        return f"^({v})" if v else ""

    def as_sub(v: str) -> str:
        v = (v or "").strip()
        if v and all(ch in "0123456789+-=()" for ch in v):
            return v.translate(sub_map)
        return f"_({v})" if v else ""

    def walk(e: etree._Element | None) -> str:
        if e is None:
            return ""
        name = _local(e.tag)
        if name == "t":
            return e.text or ""
        if name == "f":
            num = e.find("m:num", NS)
            den = e.find("m:den", NS)
            return f"({walk(num)})/({walk(den)})"
        if name == "sSup":
            base = e.find("m:e", NS)
            sup = e.find("m:sup", NS)
            return f"{walk(base)}{as_sup(walk(sup))}"
        if name == "sSub":
            base = e.find("m:e", NS)
            sub = e.find("m:sub", NS)
            return f"{walk(base)}{as_sub(walk(sub))}"
        if name == "sSubSup":
            base = e.find("m:e", NS)
            sub = e.find("m:sub", NS)
            sup = e.find("m:sup", NS)
            return f"{walk(base)}{as_sub(walk(sub))}{as_sup(walk(sup))}"
        if name == "rad":
            deg = e.find("m:deg", NS)
            val = e.find("m:e", NS)
            d = walk(deg)
            return f"root[{d}]({walk(val)})" if d else f"√({walk(val)})"
        if name == "nary":
            chr_nodes = e.xpath(".//m:naryPr/m:chr", namespaces=NS)
            op = chr_nodes[0].get(M + "val") if chr_nodes else "∑"
            sub = e.find("m:sub", NS)
            sup = e.find("m:sup", NS)
            val = e.find("m:e", NS)
            return f"{op}{as_sub(walk(sub))}{as_sup(walk(sup))}({walk(val)})"
        if name == "d":
            val = e.find("m:e", NS)
            beg = e.xpath(".//m:dPr/m:begChr/@m:val", namespaces=NS)
            end = e.xpath(".//m:dPr/m:endChr/@m:val", namespaces=NS)
            return f"{beg[0] if beg else '('}{walk(val)}{end[0] if end else ')'}"
        chunks: list[str] = []
        if e.text and e.text.strip():
            chunks.append(e.text)
        for ch in e:
            chunks.append(walk(ch))
            if ch.tail and ch.tail.strip():
                chunks.append(ch.tail)
        return "".join(chunks)

    return re.sub(r"\s+", " ", walk(elem)).strip()


def _chart_text(chart: dict[str, Any]) -> str:
    info = chart.get("chart") or {}
    lines = [
        f"图表 {chart.get('asset_id')}"
        + (f"：{info.get('title')}" if info.get("title") else "")
        + f"（{info.get('chart_type', 'unknown')}）"
    ]
    for ser in info.get("series") or []:
        name = ser.get("name") or "Series"
        cats = ser.get("categories") or []
        vals = ser.get("values") or []
        if cats or vals:
            pairs = [f"{cats[i] if i < len(cats) else i + 1}={v}" for i, v in enumerate(vals)]
            lines.append(name + ": " + ", ".join(pairs))
        elif ser.get("x_values") or ser.get("y_values"):
            pairs = [f"({x},{y})" for x, y in zip(ser.get("x_values") or [], ser.get("y_values") or [])]
            lines.append(name + ": " + ", ".join(pairs))
    return "\n".join(lines)


def _table_structure_text(b: dict[str, Any]) -> str:
    merges = b.get("merge_summary") or []
    if not merges:
        return f"结构：{b.get('rows', 0)} 行 × {b.get('cols', 0)} 列；无显式合并单元格。"
    parts: list[str] = []
    for m in merges:
        if m.get("kind") == "colspan":
            parts.append(f"r{int(m.get('r', 0)) + 1}c{int(m.get('c', 0)) + 1} 横向合并 {m.get('span')} 列")
        elif m.get("kind") == "rowspan":
            parts.append(f"r{int(m.get('r', 0)) + 1}c{int(m.get('c', 0)) + 1} 纵向合并 {m.get('span')} 行")
    return f"结构：{b.get('rows', 0)} 行 × {b.get('cols', 0)} 列；" + "；".join(parts)


class _DocxIRParser:
    def __init__(
        self,
        zf: zipfile.ZipFile,
        data: bytes,
        *,
        filename: str,
        content_type: str,
        source_material_id: str,
        options: dict[str, Any],
    ) -> None:
        self.zf = zf
        self.data = data
        self.filename = filename or "document.docx"
        self.content_type = content_type
        self.source_material_id = source_material_id
        self.sha256 = hashlib.sha256(self.data).hexdigest()
        self.document_id = "doc_" + self.sha256[:16]
        raw_max_visuals = options.get("max_visuals_per_source")
        self.max_visuals = max(0, int(raw_max_visuals)) if raw_max_visuals is not None else 0
        self.chart_dpi = max(72, min(int(options.get("chart_dpi") or 120), 300))
        raw_preview = options.get("preview_max_chars")
        self.preview_max_chars = 2000 if raw_preview is None else max(0, min(int(raw_preview), 4000))
        self.include_deleted_revisions = bool(options.get("include_deleted_revisions", False))
        self.max_uncompressed_bytes = max(
            1024 * 1024,
            int(options.get("max_uncompressed_bytes") or DEFAULT_MAX_UNCOMPRESSED_BYTES),
        )
        self.max_zip_member_bytes = min(MAX_ZIP_ENTRY_BYTES, self.max_uncompressed_bytes)
        self._actual_uncompressed_bytes: list[int] = [0]
        self._zip_member_map: dict[str, str] = {}
        for info in zf.infolist():
            norm_key = normalize_zip_part_name(info.filename or "").lower()
            self._zip_member_map[norm_key] = info.filename

        self.rels_cache: dict[str, dict[str, dict[str, str]]] = {}
        self.xml_cache: dict[str, etree._Element] = {}
        self.visuals: dict[str, DerivedVisualPayload] = {}
        self.visual_truncated = False
        self.omitted_asset_ids: list[str] = []
        self.unavailable_objects: list[dict[str, Any]] = []
        self.hyperlinks_index: list[dict[str, Any]] = []
        self.bookmarks_index: list[dict[str, Any]] = []
        self.blocks: list[dict[str, Any]] = []
        self.comments: dict[str, dict[str, Any]] = {}
        self.footnotes: dict[str, str] = {}
        self.endnotes: dict[str, str] = {}
        self.styles: dict[str, dict[str, Any]] = {}
        self.warnings: list[dict[str, Any]] = []
        self.track_changes = {"insertions": 0, "deletions": 0}
        self._ole_count = 0
        self._smartart_count = 0
        self._complex_drawingml_count = 0
        self._vml_count = 0
        self.counts = {
            k: 0
            for k in (
                "heading",
                "paragraph",
                "table",
                "image",
                "chart",
                "textbox",
                "equation",
                "hyperlink",
                "bookmark",
                "comment",
                "footnote",
                "endnote",
                "header",
                "footer",
            )
        }
        self._block_n = 0
        self._asset_n = 0
        self._table_n = 0
        self._textbox_n = 0
        self._equation_n = 0
        self._stable_maps: dict[str, dict[str, str]] = {k: {} for k in ("FN", "EN", "CMT", "HYP", "BMK")}
        self._stable_counts: dict[str, int] = {k: 0 for k in self._stable_maps}
        self._header_n = 0
        self._footer_n = 0
        self.section_stack: list[str] = []
        self._load_auxiliary()

    def _resolve_zip_member(self, part: str) -> str:
        norm_part = normalize_zip_part_name(part)
        return self._zip_member_map.get(norm_part.lower(), norm_part)

    def _xml(self, part: str) -> etree._Element | None:
        norm_part = normalize_zip_part_name(part)
        if norm_part in self.xml_cache:
            return self.xml_cache[norm_part]
        actual_member = self._resolve_zip_member(norm_part)
        try:
            raw = read_zip_member_bounded(
                self.zf,
                actual_member,
                max_bytes=self.max_zip_member_bytes,
                running_total=self._actual_uncompressed_bytes,
                max_total_bytes=self.max_uncompressed_bytes,
            )
            root = _safe_xml(raw, error_sink=self.warnings, part=norm_part)
        except KeyError:
            return None
        self.xml_cache[norm_part] = root
        return root

    def _rels(self, part: str) -> dict[str, dict[str, str]]:
        norm_part = normalize_zip_part_name(part)
        if norm_part in self.rels_cache:
            return self.rels_cache[norm_part]
        rp = normalize_zip_part_name(_rels_path(norm_part))
        out: dict[str, dict[str, str]] = {}
        try:
            raw = read_zip_member_bounded(
                self.zf,
                self._resolve_zip_member(rp),
                max_bytes=self.max_zip_member_bytes,
                running_total=self._actual_uncompressed_bytes,
                max_total_bytes=self.max_uncompressed_bytes,
            )
            root = _safe_xml(raw, error_sink=self.warnings, part=rp)
        except KeyError:
            self.rels_cache[norm_part] = out
            return out
        for rel in root.findall("{%s}Relationship" % REL_NS):
            rid = rel.get("Id") or ""
            target = rel.get("Target") or ""
            mode = rel.get("TargetMode") or ""
            out[rid] = {
                "type": rel.get("Type") or "",
                "target": target if mode == "External" else _norm_part(norm_part, target),
                "external": "1" if mode == "External" else "0",
            }
        self.rels_cache[norm_part] = out
        return out

    def _load_auxiliary(self) -> None:
        styles = self._xml("word/styles.xml")
        if styles is not None:
            for st in styles.findall(".//w:style", NS):
                sid = st.get(W + "styleId") or ""
                name_el = st.find("w:name", NS)
                outline = st.find(".//w:outlineLvl", NS)
                val_str = outline.get(W + "val") if outline is not None else None
                self.styles[sid] = {
                    "name": name_el.get(W + "val") if name_el is not None else sid,
                    "outline_level": int(val_str) if val_str and val_str.isdigit() else None,
                }
        self.comments = self._load_notes("word/comments.xml", "comment")
        self.footnotes = {
            k: v.get("text", "")
            for k, v in self._load_notes("word/footnotes.xml", "footnote").items()
            if str(k).lstrip("-").isdigit() and int(k) >= 0
        }
        self.endnotes = {
            k: v.get("text", "")
            for k, v in self._load_notes("word/endnotes.xml", "endnote").items()
            if str(k).lstrip("-").isdigit() and int(k) >= 0
        }

    def _load_notes(self, part: str, item_name: str) -> dict[str, dict[str, Any]]:
        root = self._xml(part)
        out: dict[str, dict[str, Any]] = {}
        if root is None:
            return out
        for item in root.findall(f"w:{item_name}", NS):
            iid = item.get(W + "id") or ""
            out[iid] = {
                "text": re.sub(r"\s+", " ", _text_content(item)).strip(),
                "author": item.get(W + "author") or "",
                "date": item.get(W + "date") or "",
            }
        return out

    def _next_block_id(self, prefix: str = "B") -> str:
        self._block_n += 1
        return f"{prefix}{self._block_n:05d}"

    def _next_asset_id(self, kind: str = "IMG") -> str:
        self._asset_n += 1
        return f"{kind}{self._asset_n:04d}"

    def _stable_object_id(self, kind: str, raw_key: str) -> str:
        kind = str(kind or "").upper()
        raw_key = str(raw_key or "")
        mp = self._stable_maps.setdefault(kind, {})
        if raw_key in mp:
            return mp[raw_key]
        self._stable_counts[kind] = int(self._stable_counts.get(kind, 0)) + 1
        sid = f"{kind}{self._stable_counts[kind]:04d}"
        mp[raw_key] = sid
        return sid

    def _locator(self, part: str, body_index: int, elem: etree._Element | None = None) -> dict[str, Any]:
        loc: dict[str, Any] = {"part": part, "body_index": body_index}
        if elem is not None:
            pid = elem.get(W14 + "paraId")
            if pid:
                loc["para_id"] = pid
        return loc

    def _heading_level(self, p: etree._Element) -> tuple[int | None, str]:
        pstyle = p.find("./w:pPr/w:pStyle", NS)
        sid = pstyle.get(W + "val") if pstyle is not None else ""
        st = self.styles.get(sid or "", {})
        level = st.get("outline_level")
        name = st.get("name") or sid or ""
        if level is not None:
            return int(level) + 1, name
        m = re.search(r"(?:Heading|标题)\s*([1-9])", str(name), re.I)
        return (int(m.group(1)), name) if m else (None, name)

    def _hyperlink_info(self, part: str, elem: etree._Element) -> dict[str, Any]:
        rid = elem.get(R + "id") or ""
        anchor = elem.get(W + "anchor") or ""
        text = _text_content(elem)
        raw_key = f"{part}|{rid}|{anchor}|{text}"
        hid = self._stable_object_id("HYP", raw_key)
        rel = self._rels(part).get(rid) or {} if rid else {}
        url = rel.get("target") if rel.get("external") == "1" else ""
        kind = "external" if url else ("internal" if anchor else "unknown")
        return {
            "hyperlink_id": hid,
            "text": text,
            "kind": kind,
            "url": url or "",
            "anchor": anchor or "",
            "relationship_id": rid,
        }

    def _record_visual_limit(self, block_id: str, asset_id: str = "") -> bool:
        if self.max_visuals <= 0:
            return True
        if len(self.visuals) >= self.max_visuals:
            if asset_id and asset_id not in self.omitted_asset_ids:
                self.omitted_asset_ids.append(asset_id)
            if not self.visual_truncated:
                self.visual_truncated = True
                self.warnings.append(
                    {
                        "code": "VISUAL_ASSET_LIMIT_REACHED",
                        "block_id": block_id,
                        "message": f"Exceeded per-source visual limit ({self.max_visuals}); remaining visuals kept as text references only.",
                    }
                )
            return False
        return True

    def _image_asset(self, part: str, rid: str, block_id: str, source_kind: str = "drawingml") -> dict[str, Any] | None:
        rel = self._rels(part).get(rid)
        if not rel:
            return None
        if rel.get("external") == "1":
            aid = self._next_asset_id("IMG")
            self.counts["image"] += 1
            self.warnings.append(
                {
                    "code": "EXTERNAL_IMAGE_NOT_FETCHED",
                    "block_id": block_id,
                    "asset_id": aid,
                    "url": rel.get("target"),
                }
            )
            self.unavailable_objects.append(
                {
                    "asset_id": aid,
                    "kind": "image",
                    "reason": "EXTERNAL_IMAGE_NOT_FETCHED",
                    "block_id": block_id,
                    "external_url": rel.get("target"),
                }
            )
            return {
                "asset_id": aid,
                "kind": "image",
                "anchor_block_id": block_id,
                "relationship_id": rid,
                "source_part": rel.get("target"),
                "external_url": rel.get("target"),
                "mime_type": "",
                "source_kind": source_kind,
            }
        target = normalize_zip_part_name(rel.get("target") or "")
        try:
            blob = read_zip_member_bounded(
                self.zf,
                self._resolve_zip_member(target),
                max_bytes=self.max_zip_member_bytes,
                running_total=self._actual_uncompressed_bytes,
                max_total_bytes=self.max_uncompressed_bytes,
            )
        except KeyError:
            self.warnings.append({"code": "IMAGE_PART_MISSING", "block_id": block_id, "message": f"Missing image part {target}"})
            self.unavailable_objects.append(
                {
                    "kind": "image",
                    "reason": "IMAGE_PART_MISSING",
                    "block_id": block_id,
                    "source_part": target,
                }
            )
            return None
        ext = os.path.splitext(target)[1].lower() or ".bin"
        mime = mimetypes.guess_type("x" + ext)[0] or "application/octet-stream"
        norm_bytes, norm_mime, norm_ext, width, height, _converted = image_dimensions_or_normalize(blob, mime_type=mime)
        aid = self._next_asset_id("IMG")
        self.counts["image"] += 1
        source_ref = format_source_ref(self.filename, f"{aid}@{block_id}")
        is_vector_or_unreadable = (
            width is None
            or height is None
            or norm_ext in {".wmf", ".emf", ".svg"}
            or not norm_mime.startswith("image/")
        )
        if is_vector_or_unreadable:
            self.warnings.append(
                {
                    "code": "VECTOR_IMAGE_NOT_RASTERIZED",
                    "block_id": block_id,
                    "asset_id": aid,
                    "source_part": target,
                    "mime_type": norm_mime,
                }
            )
            self.unavailable_objects.append(
                {
                    "asset_id": aid,
                    "kind": "image",
                    "reason": "VECTOR_IMAGE_NOT_RASTERIZED",
                    "block_id": block_id,
                    "source_part": target,
                    "mime_type": norm_mime,
                }
            )
        elif self._record_visual_limit(block_id, aid):
            self.visuals[aid] = DerivedVisualPayload(
                asset_id=aid,
                kind="image",
                source_ref=source_ref,
                data=norm_bytes,
                content_type=norm_mime,
                extension=norm_ext,
                sha256=bytes_sha256(norm_bytes),
                width=width,
                height=height,
            )
        return {
            "asset_id": aid,
            "kind": "image",
            "anchor_block_id": block_id,
            "relationship_id": rid,
            "source_part": target,
            "mime_type": norm_mime,
            "width": width,
            "height": height,
            "sha256": bytes_sha256(norm_bytes),
            "source_kind": source_kind,
        }

    def _chart_asset(self, part: str, rid: str, block_id: str) -> dict[str, Any] | None:
        rel = self._rels(part).get(rid)
        if not rel or rel.get("external") == "1":
            return None
        target = rel.get("target") or ""
        root = self._xml(target)
        if root is None:
            self.warnings.append({"code": "CHART_PART_MISSING", "block_id": block_id, "message": f"Missing chart part {target}"})
            self.unavailable_objects.append(
                {
                    "kind": "chart",
                    "reason": "CHART_PART_MISSING",
                    "block_id": block_id,
                    "source_part": target,
                }
            )
            return None
        try:
            info = self._parse_chart(root)
        except Exception as exc:
            self.warnings.append({"code": "CHART_PARSE_FAILED", "block_id": block_id, "message": str(exc)})
            info = {"chart_type": "unknown", "title": "", "series": []}
        aid = self._next_asset_id("CHART")
        self.counts["chart"] += 1
        png_bytes = None
        width = None
        height = None
        chart_sha = None
        try:
            png_bytes, width, height, render_warnings = render_chart_png(info, dpi=self.chart_dpi)
            for w_code in render_warnings:
                self.warnings.append({"code": w_code, "block_id": block_id, "asset_id": aid})
        except Exception as exc:
            self.warnings.append({"code": "CHART_RENDER_FAILED", "block_id": block_id, "message": str(exc)})
        source_ref = format_source_ref(self.filename, f"{aid}@{block_id}")
        if png_bytes and self._record_visual_limit(block_id, aid):
            chart_sha = bytes_sha256(png_bytes)
            self.visuals[aid] = DerivedVisualPayload(
                asset_id=aid,
                kind="chart",
                source_ref=source_ref,
                data=png_bytes,
                content_type="image/png",
                extension=".png",
                sha256=chart_sha,
                width=width,
                height=height,
                caption=info.get("title") or "",
            )
        elif not png_bytes:
            self.unavailable_objects.append(
                {
                    "asset_id": aid,
                    "kind": "chart",
                    "reason": "CHART_RENDER_UNAVAILABLE",
                    "block_id": block_id,
                    "source_part": target,
                }
            )
        return {
            "asset_id": aid,
            "kind": "chart",
            "anchor_block_id": block_id,
            "relationship_id": rid,
            "source_part": target,
            "mime_type": "image/png" if png_bytes else "",
            "width": width,
            "height": height,
            "sha256": chart_sha,
            "chart": info,
        }

    def _parse_chart(self, root: etree._Element) -> dict[str, Any]:
        chart_types = ["barChart", "lineChart", "pieChart", "doughnutChart", "areaChart", "scatterChart", "radarChart"]
        ctype = "unknown"
        chart_el = None
        for t in chart_types:
            hits = root.xpath(f".//c:{t}", namespaces=NS)
            if hits:
                ctype = t.replace("Chart", "").lower()
                chart_el = hits[0]
                break
        title = " ".join(x.text for x in root.xpath(".//c:title//a:t", namespaces=NS) if x.text).strip()
        series: list[dict[str, Any]] = []
        ser_nodes = chart_el.xpath("./c:ser", namespaces=NS) if chart_el is not None else root.xpath(".//c:ser", namespaces=NS)
        for ser in ser_nodes:
            name = " ".join(x.text for x in ser.xpath("./c:tx//c:v | ./c:tx//a:t", namespaces=NS) if x.text).strip()
            if not name:
                name = " ".join(x.text for x in ser.xpath("./c:tx//c:strCache//c:v", namespaces=NS) if x.text).strip()
            cats = [x.text or "" for x in ser.xpath("./c:cat//c:strCache/c:pt/c:v | ./c:cat//c:numCache/c:pt/c:v", namespaces=NS)]
            vals_raw = [x.text or "" for x in ser.xpath("./c:val//c:numCache/c:pt/c:v", namespaces=NS)]
            xvals_raw = [x.text or "" for x in ser.xpath("./c:xVal//c:numCache/c:pt/c:v", namespaces=NS)]
            yvals_raw = [x.text or "" for x in ser.xpath("./c:yVal//c:numCache/c:pt/c:v", namespaces=NS)]

            def nums(vs: list[str]) -> list[float | None]:
                out_nums: list[float | None] = []
                for v in vs:
                    try:
                        parsed = float(v)
                        out_nums.append(parsed if math.isfinite(parsed) else None)
                    except Exception:
                        out_nums.append(None)
                return out_nums

            series.append(
                {
                    "name": name or f"Series {len(series) + 1}",
                    "categories": cats,
                    "values": nums(vals_raw),
                    "x_values": nums(xvals_raw),
                    "y_values": nums(yvals_raw),
                }
            )
        return {"chart_type": ctype, "title": title, "series": series}

    def _paragraph_segments(self, p: etree._Element, part: str, block_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        segments: list[dict[str, Any]] = []
        meta: dict[str, Any] = {
            "hyperlinks": [],
            "bookmarks": [],
            "comments": [],
            "footnotes": [],
            "endnotes": [],
            "equations": [],
            "assets": [],
            "textboxes": [],
        }
        active_comments: list[str] = []
        comment_anchor_buf: dict[str, list[str]] = {}
        comment_anchor_done: dict[str, str] = {}

        def add_text(s: str) -> None:
            if not s:
                return
            if segments and segments[-1].get("type") == "text":
                segments[-1]["text"] += s
            else:
                segments.append({"type": "text", "text": s})
            for cid in active_comments:
                comment_anchor_buf.setdefault(cid, []).append(s)

        def attach_comment(cid: str) -> None:
            if not cid or any(str(c.get("word_id")) == cid for c in meta["comments"]):
                return
            src = dict(self.comments.get(cid) or {"text": "", "author": "", "date": ""})
            sid = self._stable_object_id("CMT", cid)
            src.update({"comment_id": sid, "word_id": cid, "anchor_text": comment_anchor_done.get(cid, "").strip()})
            meta["comments"].append(src)
            self.counts["comment"] += 1
            if segments and segments[-1].get("type") == "text":
                segments[-1]["text"] += f" [{sid}]"
            else:
                segments.append({"type": "text", "text": f"[{sid}]"})

        for child in _iter_paragraph_inline_elements(
            p,
            track_changes=self.track_changes,
            include_deleted=self.include_deleted_revisions,
        ):
            ln = _local(child.tag)
            if ln == "del":
                del_text = "".join(node.text for node in child.iter() if node.tag in {W + "delText", W + "t", M + "t"} and node.text)
                if del_text:
                    add_text(f"[DEL: {del_text}]")
                continue
            if ln == "bookmarkStart":
                raw_id = child.get(W + "id") or ""
                name = child.get(W + "name") or ""
                bid = self._stable_object_id("BMK", f"{part}|{raw_id}|{name}")
                meta["bookmarks"].append({"bookmark_id": bid, "word_id": raw_id, "name": name})
                self.counts["bookmark"] += 1
                continue
            if ln == "bookmarkEnd":
                continue
            if ln == "hyperlink":
                h = self._hyperlink_info(part, child)
                meta["hyperlinks"].append(h)
                self.counts["hyperlink"] += 1
                if h.get("kind") == "external":
                    add_text(f"{h.get('text', '')} ({h.get('url', '')})")
                elif h.get("kind") == "internal":
                    add_text(f"{h.get('text', '')} [内部链接→#{h.get('anchor', '')}]")
                else:
                    add_text(h.get("text", ""))
                continue
            if ln == "commentRangeStart":
                cid = child.get(W + "id") or ""
                if cid:
                    active_comments.append(cid)
                    comment_anchor_buf.setdefault(cid, [])
                continue
            if ln == "commentRangeEnd":
                cid = child.get(W + "id") or ""
                if cid:
                    comment_anchor_done[cid] = "".join(comment_anchor_buf.get(cid, [])).strip()
                    active_comments = [x for x in active_comments if x != cid]
                continue
            if ln == "r":
                for e in child.xpath(".//w:commentReference", namespaces=NS):
                    cid = e.get(W + "id") or ""
                    if cid and cid not in comment_anchor_done:
                        comment_anchor_done[cid] = "".join(comment_anchor_buf.get(cid, [])).strip()
                    attach_comment(cid)
                for e in child.xpath(".//w:footnoteReference", namespaces=NS):
                    wid = e.get(W + "id") or ""
                    nid = self._stable_object_id("FN", wid)
                    txt = self.footnotes.get(wid, "")
                    meta["footnotes"].append({"note_id": nid, "word_id": wid, "text": txt})
                    self.counts["footnote"] += 1
                    add_text(f" [{nid}]")
                for e in child.xpath(".//w:endnoteReference", namespaces=NS):
                    wid = e.get(W + "id") or ""
                    nid = self._stable_object_id("EN", wid)
                    txt = self.endnotes.get(wid, "")
                    meta["endnotes"].append({"note_id": nid, "word_id": wid, "text": txt})
                    self.counts["endnote"] += 1
                    add_text(f" [{nid}]")
                for me in child.xpath(".//m:oMath | .//m:oMathPara", namespaces=NS):
                    eqid = f"EQ{self._equation_n + 1:04d}"
                    self._equation_n += 1
                    self.counts["equation"] += 1
                    lin = _linear_math(me)
                    meta["equations"].append({"equation_id": eqid, "linear_text": lin})
                    segments.append({"type": "equation", "equation_id": eqid, "text": lin})
                visual_events: list[tuple[str, str, str]] = []
                for blip in child.xpath(".//a:blip", namespaces=NS):
                    rid = blip.get(R + "embed") or blip.get(R + "link") or ""
                    if rid:
                        visual_events.append(("image", rid, "drawingml"))
                for chart in child.xpath(".//c:chart", namespaces=NS):
                    rid = chart.get(R + "id") or ""
                    if rid:
                        visual_events.append(("chart", rid, ""))
                for im in child.xpath(".//v:imagedata", namespaces=NS):
                    rid = im.get(R + "id") or im.get("id") or ""
                    if rid:
                        visual_events.append(("image", rid, "vml"))
                seen: set[tuple[str, str]] = set()
                for typ, rid, src in visual_events:
                    key = (typ, rid)
                    if key in seen:
                        continue
                    seen.add(key)
                    asset = self._image_asset(part, rid, block_id, src) if typ == "image" else self._chart_asset(part, rid, block_id)
                    if asset:
                        meta["assets"].append(asset)
                        segments.append({"type": "asset", "asset_id": asset["asset_id"], "kind": asset["kind"]})
                for tx in child.xpath(".//w:txbxContent", namespaces=NS):
                    txt = re.sub(r"\s+", " ", _text_content(tx)).strip()
                    if txt:
                        tid = f"TBX{self._textbox_n + 1:04d}"
                        self._textbox_n += 1
                        self.counts["textbox"] += 1
                        meta["textboxes"].append({"textbox_id": tid, "text": txt})
                        segments.append({"type": "textbox", "textbox_id": tid, "text": txt})
                if child.xpath(".//o:OLEObject", namespaces=NS):
                    self._ole_count += 1
                    self.warnings.append({"code": "OLE_DETECTED_UNSUPPORTED", "block_id": block_id})
                if child.xpath('.//*[local-name()="relIds" and namespace-uri()="http://schemas.openxmlformats.org/drawingml/2006/diagram"]'):
                    self._smartart_count += 1
                    self.warnings.append({"code": "SMARTART_DETECTED_UNSUPPORTED", "block_id": block_id})
                texts: list[str] = []
                for t in child.xpath("./w:t | ./w:tab | ./w:br", namespaces=NS):
                    n = _local(t.tag)
                    if n == "t":
                        texts.append(t.text or "")
                    elif n == "tab":
                        texts.append("\t")
                    elif n == "br":
                        texts.append("\n")
                add_text("".join(texts))
                continue
            if ln in {"oMath", "oMathPara"}:
                eqid = f"EQ{self._equation_n + 1:04d}"
                self._equation_n += 1
                self.counts["equation"] += 1
                lin = _linear_math(child)
                meta["equations"].append({"equation_id": eqid, "linear_text": lin})
                segments.append({"type": "equation", "equation_id": eqid, "text": lin})
                continue
            if ln == "fldSimple":
                add_text(_text_content(child))

        for cid in list(comment_anchor_buf):
            if cid and cid not in comment_anchor_done:
                comment_anchor_done[cid] = "".join(comment_anchor_buf.get(cid, [])).strip()
            attach_comment(cid)
        return segments, meta

    def _table_block(self, tbl: etree._Element, part: str, body_index: int, scope: str = "body") -> dict[str, Any]:
        self._table_n += 1
        tid = f"TBL{self._table_n:04d}"
        bid = self._next_block_id("B")
        rows: list[list[str]] = []
        cells: list[dict[str, Any]] = []
        max_grid_col = 0
        for ri, tr in enumerate(_iter_table_children(tbl, "tr")):
            row: list[str] = []
            grid_c = 0
            for ci, tc in enumerate(_iter_table_children(tr, "tc")):
                paras: list[str] = []
                for el in _iter_block_elements(tc):
                    if _local(el.tag) == "p":
                        txt = _paragraph_text_with_breaks(el)
                        if txt.strip():
                            txt = re.sub(r"[ \t]+", " ", txt)
                            txt = re.sub(r" *\n *", "\n", txt).strip()
                            paras.append(txt)
                txt = "\n".join(paras).strip()
                span = tc.find("./w:tcPr/w:gridSpan", NS)
                colspan = int(span.get(W + "val")) if span is not None and (span.get(W + "val") or "").isdigit() else 1
                vm = tc.find("./w:tcPr/w:vMerge", NS)
                vmerge = (vm.get(W + "val") or "continue") if vm is not None else ""
                row.append(txt)
                cells.append(
                    {"r": ri, "c": ci, "grid_c": grid_c, "text": txt, "colspan": colspan, "vmerge": vmerge, "rowspan": 1}
                )
                grid_c += colspan
            max_grid_col = max(max_grid_col, grid_c)
            rows.append(row)

        by_pos = {(c["r"], c["grid_c"]): c for c in cells}
        merge_summary: list[dict[str, Any]] = []
        for c in cells:
            if c.get("colspan", 1) > 1:
                merge_summary.append(
                    {"kind": "colspan", "r": c["r"], "c": c["grid_c"], "span": c["colspan"]}
                )
            if c.get("vmerge") == "restart":
                span_cnt = 1
                rr = c["r"] + 1
                while True:
                    nxt = by_pos.get((rr, c["grid_c"]))
                    if not nxt or nxt.get("vmerge") != "continue":
                        break
                    span_cnt += 1
                    rr += 1
                c["rowspan"] = span_cnt
                merge_summary.append(
                    {"kind": "rowspan", "r": c["r"], "c": c["grid_c"], "span": span_cnt}
                )
        md = _markdown_table(rows)
        self.counts["table"] += 1
        return {
            "block_id": bid,
            "type": "table",
            "table_id": tid,
            "order": self._block_n,
            "scope": scope,
            "rows": len(rows),
            "cols": max_grid_col,
            "cells": cells,
            "merge_summary": merge_summary,
            "markdown": md,
            "section_path": list(self.section_stack),
            "locator": self._locator(part, body_index, tbl),
        }

    def _detect_package_capabilities(self) -> dict[str, int]:
        """Scan package parts and content-bearing Word XML for OLE, SmartArt, complex DrawingML, and VML."""
        names = set(self._zip_member_map.values())
        skip_exact = {
            "word/styles.xml",
            "word/numbering.xml",
            "word/settings.xml",
            "word/fontTable.xml",
            "word/webSettings.xml",
        }
        skip_prefix = ("word/charts/", "word/diagrams/", "word/theme/")
        ole_xml = 0
        smartart_rel = 0
        vml_objects = 0
        complex_drawingml = 0
        for name in names:
            norm = normalize_zip_part_name(name)
            if not (norm.startswith("word/") and norm.endswith(".xml")):
                continue
            if norm in skip_exact or any(norm.startswith(p) for p in skip_prefix):
                continue
            root = self._xml(norm)
            if root is None:
                continue
            try:
                ole_xml += len(root.xpath(".//o:OLEObject", namespaces=NS))
                smartart_rel += len(
                    root.xpath(
                        './/*[local-name()="relIds" and namespace-uri()="http://schemas.openxmlformats.org/drawingml/2006/diagram"]'
                    )
                )
                v_shapes = root.xpath(".//v:shape | .//v:group", namespaces=NS)
                vml_objects += len(v_shapes)
                if not v_shapes:
                    vml_objects += len(root.xpath(".//v:imagedata", namespaces=NS))
                complex_drawingml += len(
                    root.xpath(
                        './/*[namespace-uri()="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" and local-name()="wsp"]'
                        ' | .//*[namespace-uri()="http://schemas.microsoft.com/office/word/2010/wordprocessingGroup" and (local-name()="wgp" or local-name()="grpSp")]'
                    )
                )
            except Exception:
                continue
        embedding_parts = [n for n in names if normalize_zip_part_name(n).startswith("word/embeddings/") and not n.endswith("/")]
        smartart_data = [n for n in names if re.match(r"^word/diagrams/data\d*\.xml$", normalize_zip_part_name(n))]
        return {
            "ole": max(ole_xml, len(embedding_parts)),
            "ole_package_parts": len(embedding_parts),
            "smartart": max(smartart_rel, len(smartart_data)),
            "smartart_package_parts": len(smartart_data),
            "complex_drawingml": complex_drawingml,
            "vml": vml_objects,
        }

    def _parse_part_blocks(self, part: str, scope: str = "body") -> list[dict[str, Any]]:
        root = self._xml(part)
        if root is None:
            return []
        container = root.find("w:body", NS) if scope == "body" else root
        if container is None:
            return []
        result: list[dict[str, Any]] = []
        for idx, el in enumerate(_iter_block_elements(container)):
            ln = _local(el.tag)
            if ln == "p":
                bid = self._next_block_id("B")
                level, style_name = self._heading_level(el)
                segs, meta = self._paragraph_segments(el, part, bid)
                display: list[str] = []
                for s in segs:
                    styp = s.get("type")
                    if styp == "text":
                        display.append(s.get("text", ""))
                    elif styp == "asset":
                        display.append(f"[{s.get('asset_id')}]")
                    elif styp == "equation":
                        display.append(f"[{s.get('equation_id')}: {s.get('text', '')}]")
                    elif styp == "textbox":
                        display.append(f"[{s.get('textbox_id')}: {s.get('text', '')}]")
                text = "".join(display).strip()
                btype = "heading" if level else "paragraph"
                if level and text:
                    while len(self.section_stack) >= level:
                        self.section_stack.pop()
                    while len(self.section_stack) < level - 1:
                        self.section_stack.append("")
                    self.section_stack.append(text[:180])
                    self.counts["heading"] += 1
                else:
                    self.counts["paragraph"] += 1
                result.append(
                    {
                        "block_id": bid,
                        "type": btype,
                        "order": self._block_n,
                        "scope": scope,
                        "text": text,
                        "segments": segs,
                        "style": style_name,
                        "heading_level": level,
                        "section_path": list(self.section_stack),
                        "locator": self._locator(part, idx, el),
                        **meta,
                    }
                )
            elif ln == "tbl":
                result.append(self._table_block(el, part, idx, scope))
        return result

    @staticmethod
    def _caption_kind(text: str) -> str:
        t = re.sub(r"\s+", " ", str(text or "")).strip()
        if re.match(r"^(?:图|Figure)\s*[0-9一二三四五六七八九十]+\s*[:：.、-]", t, re.I):
            return "figure"
        if re.match(r"^(?:表|Table)\s*[0-9一二三四五六七八九十]+\s*[:：.、-]", t, re.I):
            return "table"
        return ""

    def _bind_captions(self, blocks: list[dict[str, Any]]) -> None:
        for i, b in enumerate(blocks):
            if b.get("scope") != "body":
                continue
            if b.get("type") == "table" and not b.get("caption"):
                for j in (i - 1, i + 1):
                    if 0 <= j < len(blocks):
                        cb = blocks[j]
                        if cb.get("scope") == "body" and cb.get("type") in {"paragraph", "heading"}:
                            plain = re.sub(r"\[[A-Z]+\d+[^\]]*\]", "", cb.get("text", "")).strip()
                            if self._caption_kind(plain) == "table":
                                b["caption"] = plain
                                b["caption_block_id"] = cb.get("block_id")
                                break
            assets = b.get("assets") or []
            if assets:
                candidates = [
                    blocks[j]
                    for j in (i + 1, i - 1, i + 2)
                    if 0 <= j < len(blocks)
                    and blocks[j].get("scope") == "body"
                    and blocks[j].get("type") in {"paragraph", "heading"}
                ]
                for a in assets:
                    if not a.get("caption"):
                        for cb in candidates:
                            plain = re.sub(r"\[[A-Z]+\d+[^\]]*\]", "", cb.get("text", "")).strip()
                            if self._caption_kind(plain) == "figure":
                                a["caption"] = plain
                                a["caption_block_id"] = cb.get("block_id")
                                break
                    if not a.get("caption") and not a.get("semantic_label"):
                        for j in (i - 1, i - 2, i + 1):
                            if not (0 <= j < len(blocks)):
                                continue
                            cb = blocks[j]
                            if cb.get("scope") != "body" or cb.get("type") not in {"paragraph", "heading"}:
                                continue
                            plain = re.sub(r"\[[A-Z]+\d+[^\]]*\]", "", cb.get("text", "")).strip()
                            if 0 < len(plain) <= 100 and (plain.endswith("图") or re.match(r"^.{0,40}图[:：]", plain)):
                                a["semantic_label"] = plain
                                a["semantic_label_block_id"] = cb.get("block_id")
                                break
                    if a.get("asset_id") in self.visuals:
                        self.visuals[a["asset_id"]].caption = str(a.get("caption") or "")
                        self.visuals[a["asset_id"]].semantic_label = str(a.get("semantic_label") or "")

    def _section_descriptors(self) -> list[dict[str, Any]]:
        root = self._xml("word/document.xml")
        body = root.find("w:body", NS) if root is not None else None
        if body is None:
            return []
        rels = self._rels("word/document.xml")
        sectprs: list[tuple[int, etree._Element]] = []
        body_children = _iter_block_elements(body)
        for idx, el in enumerate(body_children):
            if _local(el.tag) == "p":
                sp = el.find("./w:pPr/w:sectPr", NS)
                if sp is not None:
                    sectprs.append((idx, sp))
        final_sp = body.find("./w:sectPr", NS)
        if final_sp is not None:
            sectprs.append((max(0, len(body_children) - 1), final_sp))
        out: list[dict[str, Any]] = []
        for si, (end_idx, sp) in enumerate(sectprs, 1):
            item: dict[str, Any] = {"section_index": si, "end_body_index": end_idx, "headers": [], "footers": []}
            for tag, key in (("headerReference", "headers"), ("footerReference", "footers")):
                for ref in sp.findall(f"w:{tag}", NS):
                    rid = ref.get(R + "id") or ""
                    rel = rels.get(rid) or {}
                    if rel.get("target"):
                        item[key].append({"type": ref.get(W + "type") or "default", "rid": rid, "part": rel.get("target")})
            out.append(item)
        if not out:
            item = {"section_index": 1, "end_body_index": None, "headers": [], "footers": []}
            for rid, rel in rels.items():
                typ = rel.get("type", "")
                if typ.endswith("/header") and rel.get("external") == "0":
                    item["headers"].append({"type": "default", "rid": rid, "part": rel["target"]})
                if typ.endswith("/footer") and rel.get("external") == "0":
                    item["footers"].append({"type": "default", "rid": rid, "part": rel["target"]})
            if item["headers"] or item["footers"]:
                out = [item]
        return out

    def parse(self) -> ParsedDocumentResult:
        body = self._parse_part_blocks("word/document.xml", "body")
        self._bind_captions(body)
        all_blocks = list(body)
        sections = self._section_descriptors()
        saved_sections = list(self.section_stack)
        for sec in sections:
            si = int(sec.get("section_index") or 0)
            for h in sec.get("headers") or []:
                self._header_n += 1
                oid = f"HDR{self._header_n:04d}"
                hf_type = str(h.get("type") or "default")
                self.section_stack = [f"Section {si}"]
                bs = self._parse_part_blocks(h.get("part") or "", "header")
                self.counts["header"] += 1
                for b in bs:
                    b["section_index"] = si
                    b["scope_object_id"] = oid
                    b["header_footer_type"] = hf_type
                all_blocks.extend(bs)
            for f in sec.get("footers") or []:
                self._footer_n += 1
                oid = f"FTR{self._footer_n:04d}"
                hf_type = str(f.get("type") or "default")
                self.section_stack = [f"Section {si}"]
                bs = self._parse_part_blocks(f.get("part") or "", "footer")
                self.counts["footer"] += 1
                for b in bs:
                    b["section_index"] = si
                    b["scope_object_id"] = oid
                    b["header_footer_type"] = hf_type
                all_blocks.extend(bs)
        self.section_stack = saved_sections

        if self.track_changes["insertions"] or self.track_changes["deletions"]:
            self.warnings.append(
                {
                    "code": "TRACK_CHANGES_NORMALIZED",
                    "insertions_accepted": self.track_changes["insertions"],
                    "deletions_skipped": self.track_changes["deletions"],
                }
            )

        units: list[dict[str, Any]] = []
        units_index: list[dict[str, Any]] = []
        visuals_index: list[dict[str, Any]] = []
        tables_index: list[dict[str, Any]] = []
        citation_index: list[dict[str, Any]] = []
        outline: list[dict[str, Any]] = []
        section_unit_map: dict[str, list[str]] = {}
        active_section_id = "SEC0000"
        sec_counter = 0

        def _append_unit(
            *,
            kind: str,
            scope: str,
            source_ref: str,
            section_path: list[str],
            heading_level: int | None = None,
            text: str = "",
            visual: dict[str, Any] | None = None,
            header_footer_type: str | None = None,
        ) -> str:
            idx = len(units)
            uid = f"U{idx + 1:05d}"
            full_source_ref = format_source_ref(self.filename, source_ref)
            unit_obj: dict[str, Any] = {
                "unit_id": uid,
                "unit_index": idx,
                "kind": kind,
                "scope": scope,
                "source_ref": full_source_ref,
                "section_id": active_section_id,
                "section_path": list(section_path),
                "heading_level": heading_level,
                "text": text,
                "char_count": len(text),
            }
            if header_footer_type:
                unit_obj["header_footer_type"] = header_footer_type
            if visual is not None:
                unit_obj["visual"] = visual
            units.append(unit_obj)
            section_unit_map.setdefault(active_section_id, []).append(uid)
            index_entry: dict[str, Any] = {
                "unit_id": uid,
                "unit_index": idx,
                "kind": kind,
                "scope": scope,
                "source_ref": full_source_ref,
                "section_id": active_section_id,
                "char_count": len(text),
            }
            if header_footer_type:
                index_entry["header_footer_type"] = header_footer_type
            if visual is not None:
                index_entry["asset_id"] = visual.get("asset_id")
            units_index.append(index_entry)
            return uid

        for b in all_blocks:
            bref = f"[{self.filename}#{b.get('block_id')}]"
            scope = str(b.get("scope") or "body")
            hf_type = str(b.get("header_footer_type") or "") or None
            sec_path = list(b.get("section_path") or [])
            scope_prefix = (
                f"[{self.filename}#{b.get('scope_object_id')}@{b.get('block_id')}] Section {b.get('section_index')} {scope}({hf_type or 'default'})\n"
                if scope in {"header", "footer"} and b.get("scope_object_id")
                else ""
            )
            heading_title = str(b.get("text") or "").strip()
            if b.get("type") == "heading" and scope == "body" and heading_title:
                sec_counter += 1
                active_section_id = f"SEC{sec_counter:04d}"
                outline.append(
                    {
                        "section_id": active_section_id,
                        "block_id": str(b.get("block_id") or ""),
                        "source_ref": format_source_ref(self.filename, str(b.get("block_id") or "")),
                        "title": heading_title[:180],
                        "level": b.get("heading_level"),
                        "start_unit_index": len(units),
                        "end_unit_index": len(units),
                    }
                )
            if b.get("type") in {"heading", "paragraph"}:
                textbuf = ""

                def flush_text() -> str | None:
                    nonlocal textbuf
                    t = textbuf.strip()
                    created_uid: str | None = None
                    if t:
                        full = f"{scope_prefix}{bref}\n{t}"
                        created_uid = _append_unit(
                            kind="heading" if b.get("type") == "heading" else "paragraph",
                            scope=scope,
                            source_ref=str(b.get("block_id") or ""),
                            section_path=sec_path,
                            heading_level=b.get("heading_level"),
                            text=full,
                            header_footer_type=hf_type,
                        )
                    textbuf = ""
                    return created_uid

                asset_map = {a.get("asset_id"): a for a in b.get("assets") or []}
                text_unit_ids: list[str] = []
                for seg in b.get("segments") or []:
                    styp = seg.get("type")
                    if styp == "text":
                        textbuf += seg.get("text", "")
                    elif styp == "equation":
                        textbuf += f"\n[{self.filename}#{seg.get('equation_id')}@{b.get('block_id')}] 公式：{seg.get('text', '')}\n"
                    elif styp == "textbox":
                        textbuf += f"\n[{self.filename}#{seg.get('textbox_id')}@{b.get('block_id')}] 文本框：{seg.get('text', '')}\n"
                    elif styp == "asset":
                        flushed_uid = flush_text()
                        if flushed_uid:
                            text_unit_ids.append(flushed_uid)
                        a = asset_map.get(seg.get("asset_id")) or {}
                        aid = str(a.get("asset_id") or "")
                        vis_payload = self.visuals.get(aid)
                        caption = str(a.get("caption") or "")
                        sem_label = str(a.get("semantic_label") or "")
                        if a.get("kind") == "chart":
                            cap_line = (
                                f"\n图题：{caption} [caption_block={a.get('caption_block_id')}]"
                                if caption
                                else ""
                            )
                            fallback_text = f"[{self.filename}#{aid}@{b.get('block_id')}]\n{_chart_text(a)}{cap_line}"
                        elif a.get("external_url"):
                            fallback_text = f"[{self.filename}#{aid}@{b.get('block_id')}] 外部图片链接：{a.get('external_url')}"
                        else:
                            cap_text = caption or sem_label or "图片/图形资产"
                            fallback_text = f"[{self.filename}#{aid}@{b.get('block_id')}] {cap_text}"
                        vis_meta = (
                            {
                                "asset_id": aid,
                                "kind": a.get("kind") or "image",
                                "media_kind": "image",
                                "content_type": vis_payload.content_type,
                                "sha256": vis_payload.sha256,
                                "width": vis_payload.width,
                                "height": vis_payload.height,
                                "size_bytes": len(vis_payload.data),
                                "caption": caption,
                                "semantic_label": sem_label,
                                "alt_text": caption or sem_label or aid,
                            }
                            if vis_payload is not None
                            else None
                        )
                        uid = _append_unit(
                            kind="visual",
                            scope=scope,
                            source_ref=f"{aid}@{b.get('block_id')}",
                            section_path=sec_path,
                            text=fallback_text,
                            visual=vis_meta,
                            header_footer_type=hf_type,
                        )
                        if vis_payload is not None:
                            visuals_index.append(
                                {
                                    "asset_id": aid,
                                    "kind": vis_payload.kind,
                                    "unit_id": uid,
                                    "source_ref": vis_payload.source_ref,
                                    "content_type": vis_payload.content_type,
                                    "sha256": vis_payload.sha256,
                                    "width": vis_payload.width,
                                    "height": vis_payload.height,
                                    "size_bytes": len(vis_payload.data),
                                    "caption": caption,
                                }
                            )
                flushed_uid = flush_text()
                if flushed_uid:
                    text_unit_ids.append(flushed_uid)
                anchor_uid = text_unit_ids[-1] if text_unit_ids else None
                for h in b.get("hyperlinks") or []:
                    self.hyperlinks_index.append(
                        {
                            "hyperlink_id": h.get("hyperlink_id"),
                            "kind": h.get("kind"),
                            "text": h.get("text"),
                            "url": h.get("url"),
                            "anchor": h.get("anchor"),
                            "block_id": b.get("block_id"),
                            "unit_id": anchor_uid,
                        }
                    )
                    citation_index.append(
                        {
                            "kind": "hyperlink",
                            "id": h.get("hyperlink_id"),
                            "block_id": b.get("block_id"),
                            "unit_id": anchor_uid,
                        }
                    )
                for bmk in b.get("bookmarks") or []:
                    self.bookmarks_index.append(
                        {
                            "bookmark_id": bmk.get("bookmark_id"),
                            "name": bmk.get("name"),
                            "block_id": b.get("block_id"),
                            "unit_id": anchor_uid,
                        }
                    )
                    citation_index.append(
                        {
                            "kind": "bookmark",
                            "id": bmk.get("bookmark_id"),
                            "block_id": b.get("block_id"),
                            "unit_id": anchor_uid,
                        }
                    )

                for note in b.get("footnotes") or []:
                    nuid = _append_unit(
                        kind="note",
                        scope=scope,
                        source_ref=f"{note.get('note_id')}@{b.get('block_id')}",
                        section_path=sec_path,
                        text=f"[{self.filename}#{note.get('note_id')}@{b.get('block_id')}]\n脚注：{note.get('text', '')}",
                        header_footer_type=hf_type,
                    )
                    citation_index.append(
                        {"kind": "footnote", "id": note.get("note_id"), "block_id": b.get("block_id"), "unit_id": nuid}
                    )
                for note in b.get("endnotes") or []:
                    nuid = _append_unit(
                        kind="note",
                        scope=scope,
                        source_ref=f"{note.get('note_id')}@{b.get('block_id')}",
                        section_path=sec_path,
                        text=f"[{self.filename}#{note.get('note_id')}@{b.get('block_id')}]\n尾注：{note.get('text', '')}",
                        header_footer_type=hf_type,
                    )
                    citation_index.append(
                        {"kind": "endnote", "id": note.get("note_id"), "block_id": b.get("block_id"), "unit_id": nuid}
                    )
                for c in b.get("comments") or []:
                    details = [
                        f"[{self.filename}#{c.get('comment_id')}@{b.get('block_id')}]",
                        f"批注作者：{c.get('author') or '未知'}",
                    ]
                    if c.get("date"):
                        details.append(f"批注时间：{c.get('date')}")
                    if c.get("anchor_text"):
                        details.append(f"锚定文本：{c.get('anchor_text')}")
                    details.append(f"批注正文：{c.get('text', '')}")
                    cuid = _append_unit(
                        kind="note",
                        scope=scope,
                        source_ref=f"{c.get('comment_id')}@{b.get('block_id')}",
                        section_path=sec_path,
                        text="\n".join(details),
                        header_footer_type=hf_type,
                    )
                    citation_index.append(
                        {"kind": "comment", "id": c.get("comment_id"), "block_id": b.get("block_id"), "unit_id": cuid}
                    )
            elif b.get("type") == "table":
                caption = (
                    f"\n表题：{b.get('caption')} [caption_block={b.get('caption_block_id')}]"
                    if b.get("caption")
                    else ""
                )
                txt = f"[{self.filename}#{b.get('table_id')}]\n{_table_structure_text(b)}{caption}\n{b.get('markdown', '')}"
                uid = _append_unit(
                    kind="table",
                    scope=scope,
                    source_ref=str(b.get("table_id") or b.get("block_id") or ""),
                    section_path=sec_path,
                    text=txt,
                    header_footer_type=hf_type,
                )
                tables_index.append(
                    {
                        "table_id": b.get("table_id"),
                        "block_id": b.get("block_id"),
                        "source_ref": format_source_ref(self.filename, str(b.get("table_id") or b.get("block_id") or "")),
                        "unit_id": uid,
                        "caption": str(b.get("caption") or "")[:180],
                        "rows": int(b.get("rows") or 0),
                        "cols": int(b.get("cols") or 0),
                        "has_merged_cells": bool(b.get("merge_summary")),
                        "merge_summary": b.get("merge_summary") or [],
                        "char_len": len(txt),
                    }
                )
            if outline and scope == "body" and units:
                outline[-1]["end_unit_index"] = max(int(outline[-1]["start_unit_index"]), len(units) - 1)

        total_chars = sum(int(u.get("char_count") or 0) for u in units)

        def _dim(support: str, count: int, *, partial_if: bool = False, unsupported: bool = False) -> dict[str, Any]:
            if unsupported:
                status = "unsupported" if count > 0 else "not_present"
            elif count <= 0:
                status = "not_present"
            elif partial_if:
                status = "partial"
            else:
                status = "complete"
            return {"support": support, "detected_count": count, "status": status}

        pkg_caps = self._detect_package_capabilities()
        total_ole = max(int(self._ole_count), int(pkg_caps["ole"]))
        total_smartart = max(int(self._smartart_count), int(pkg_caps["smartart"]))
        self._complex_drawingml_count = int(pkg_caps["complex_drawingml"])
        self._vml_count = int(pkg_caps["vml"])
        if pkg_caps["ole_package_parts"] > 0:
            self.warnings.append(
                {
                    "code": "OLE_PACKAGE_PARTS_PRESENT",
                    "count": pkg_caps["ole_package_parts"],
                }
            )
        if pkg_caps["smartart_package_parts"] > 0:
            self.warnings.append(
                {
                    "code": "SMARTART_PACKAGE_PARTS_PRESENT",
                    "count": pkg_caps["smartart_package_parts"],
                }
            )
        if self._complex_drawingml_count > 0:
            self.warnings.append(
                {
                    "code": "COMPLEX_DRAWINGML_DETECTED",
                    "count": self._complex_drawingml_count,
                }
            )
        if self._vml_count > 0:
            self.warnings.append(
                {
                    "code": "VML_OBJECTS_DETECTED",
                    "count": self._vml_count,
                }
            )

        tc_count = int(self.track_changes.get("insertions") or 0) + int(self.track_changes.get("deletions") or 0)
        unavail_img = any(x.get("kind") == "image" for x in self.unavailable_objects)
        unavail_chart = any(x.get("kind") == "chart" for x in self.unavailable_objects)
        text_count = int(self.counts.get("heading") or 0) + int(self.counts.get("paragraph") or 0)
        hf_count = int(self.counts.get("header") or 0) + int(self.counts.get("footer") or 0)
        completeness = {
            "text": _dim("complete", text_count),
            "tables": _dim("complete", int(self.counts.get("table") or 0)),
            "images": _dim("conditional", int(self.counts.get("image") or 0), partial_if=unavail_img),
            "charts": _dim("best_effort_structured_plus_render", int(self.counts.get("chart") or 0), partial_if=unavail_chart),
            "textboxes": _dim("complete", int(self.counts.get("textbox") or 0)),
            "equations": _dim("complete", int(self.counts.get("equation") or 0)),
            "hyperlinks": _dim("complete", int(self.counts.get("hyperlink") or 0)),
            "bookmarks": _dim("complete", int(self.counts.get("bookmark") or 0)),
            "comments": _dim("complete", int(self.counts.get("comment") or 0)),
            "footnotes": _dim("complete", int(self.counts.get("footnote") or 0)),
            "endnotes": _dim("complete", int(self.counts.get("endnote") or 0)),
            "headers_footers": _dim("complete", hf_count),
            "tracked_changes": _dim("normalized", tc_count),
            "ole": _dim("detected_only", total_ole, unsupported=True),
            "smartart": _dim("detected_only", total_smartart, unsupported=True),
            "complex_drawingml": _dim("detected_only", self._complex_drawingml_count, unsupported=True),
            "vml": _dim("detected_only", self._vml_count, unsupported=True),
        }
        integrity_info = compute_ir_integrity(
            units,
            completeness=completeness,
            unavailable_objects=self.unavailable_objects,
            omitted_item_count=len(self.omitted_asset_ids),
            projection_truncated=self.visual_truncated,
            truncation_reasons=["VISUAL_ASSET_LIMIT_REACHED"] if self.visual_truncated else None,
        )
        head_preview, tail_preview = build_head_tail_previews(
            units,
            preview_max_chars=self.preview_max_chars,
        )
        manifest = {
            "schema_version": "relay-material-manifest/1",
            "parser_version": PARSER_VERSION,
            "document_id": self.document_id,
            "source_material_id": self.source_material_id,
            "filename": self.filename,
            "content_type": self.content_type,
            "source_sha256": self.sha256,
            "char_count": total_chars,
            "estimated_tokens": max(1, total_chars // 2),
            "head_preview": head_preview,
            "tail_preview": tail_preview,
            "counts": {
                **self.counts,
                "unit_count": len(units),
                "total_chars": total_chars,
                "visual_count": len(visuals_index),
                "table_count": len(tables_index),
                "visuals_materialized": len(visuals_index),
                "omitted_assets": len(self.omitted_asset_ids),
                "unavailable_objects": len(self.unavailable_objects),
            },
            "completeness": completeness,
            "integrity": integrity_info,
            "omitted_asset_ids": self.omitted_asset_ids,
            "unavailable_objects": self.unavailable_objects,
            "outline": outline,
            "tables_index": tables_index,
            "visual_assets": visuals_index,
            "object_index": units_index,
            "warnings": self.warnings,
        }
        ir_structure = {
            "schema_version": "relay-ir-structure/1",
            "document_id": self.document_id,
            "outline": outline,
            "section_unit_map": section_unit_map,
            "counts": self.counts,
            "completeness": completeness,
            "integrity": integrity_info,
            "tables_index": tables_index,
            "visual_assets": visuals_index,
            "hyperlinks_index": self.hyperlinks_index,
            "bookmarks_index": self.bookmarks_index,
            "citation_index": citation_index,
        }
        return ParsedDocumentResult(
            parser_version=PARSER_VERSION,
            manifest=manifest,
            ir_sequence_lines=units,
            ir_structure=ir_structure,
            derived_visuals=list(self.visuals.values()),
        )


def parse_docx_bytes(
    raw_bytes: bytes,
    *,
    filename: str,
    content_type: str,
    source_material_id: str = "",
    options: dict[str, Any] | None = None,
) -> ParsedDocumentResult:
    opts = dict(options or {})
    max_ratio = float(opts.get("max_zip_ratio") or 100.0)
    max_uncompressed = int(opts.get("max_uncompressed_bytes") or DEFAULT_MAX_UNCOMPRESSED_BYTES)
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            validate_docx_archive(
                zf,
                max_ratio=max_ratio,
                max_uncompressed_bytes=max_uncompressed,
            )
            parser = _DocxIRParser(
                zf,
                raw_bytes,
                filename=filename,
                content_type=content_type,
                source_material_id=source_material_id,
                options=opts,
            )
            return parser.parse()
    except zipfile.BadZipFile as exc:
        raise ParseValidationError("DOCX_MALFORMED_ARCHIVE", "Uploaded DOCX is not a valid zip archive") from exc
