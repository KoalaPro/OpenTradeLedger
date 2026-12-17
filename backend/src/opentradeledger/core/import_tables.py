from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Sequence

from opentradeledger.core.import_columns import (
    _DATE_8_RE,
    _H_UID,
    _KNOWN_HEADER_SET,
    _UID_RE,
    ExtractedTable,
    _clean_cell,
    _norm_header_key,
    _pick,
)

MAX_ARCHIVE_DEPTH = 3
MAX_EXTRACTED_FILES = 200
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024  # 100 MB safety guard
_TS_MS_RE = re.compile(r"^1[6-9]\d{11}$")


def _detect_uid_from_filename(filename: str) -> str:
    stem = Path(filename).stem
    m = _UID_RE.search(stem)
    if m:
        cand = m.group(1)
        if _DATE_8_RE.match(cand) or _TS_MS_RE.match(cand):
            return ""
        return cand
    return ""


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_csv_bytes(raw: bytes, source_name: str, detected_uid: str = "") -> ExtractedTable:
    text = _decode_text(raw)
    lines = text.splitlines()
    # Skip leading banner/metadata lines before the actual header if any
    header_idx = 0
    for idx, line in enumerate(lines[:6]):
        if line.count(",") >= 3 or line.count("\t") >= 3:
            header_idx = idx
            break
    sliced = "\n".join(lines[header_idx:])
    delimiter = "\t" if (lines and lines[header_idx].count("\t") > lines[header_idx].count(",")) else ","
    reader = csv.reader(io.StringIO(sliced), delimiter=delimiter)
    all_rows = list(reader)
    if not all_rows:
        return ExtractedTable(source_name=source_name, headers=[], rows=[], detected_uid=detected_uid)
    headers = [_clean_cell(h) for h in all_rows[0]]
    dict_rows: list[dict[str, str]] = []
    for raw_r in all_rows[1:]:
        if not any(_clean_cell(c) for c in raw_r):
            continue
        row_obj = {headers[i]: _clean_cell(raw_r[i]) if i < len(raw_r) else "" for i in range(len(headers)) if headers[i]}
        if row_obj:
            dict_rows.append(row_obj)
    in_file_uid = ""
    if dict_rows:
        uid_cand = _pick(dict_rows[0], _H_UID)
        if re.fullmatch(r"\d{6,15}", uid_cand):
            in_file_uid = uid_cand
    uid_found = in_file_uid or detected_uid or _detect_uid_from_filename(source_name)
    return ExtractedTable(
        source_name=source_name,
        headers=[h for h in headers if h],
        rows=dict_rows,
        detected_uid=uid_found,
        raw_row_count=len(dict_rows),
    )


_XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_COL_RE = re.compile(r"^([A-Za-z]+)")


def _xlsx_col_to_index(cell_ref: str) -> int:
    m = _XLSX_COL_RE.match(cell_ref)
    if not m:
        return -1
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _xlsx_read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    ns = f"{{{_XLSX_MAIN_NS}}}"
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except ET.ParseError:
        return []
    out: list[str] = []
    for si in root.findall(f"{ns}si"):
        out.append("".join(t.text or "" for t in si.iter(f"{ns}t")))
    return out


def _xlsx_list_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    """Return list of (sheet_name, xml_path_in_zip) without third-party dependencies."""
    names = set(zf.namelist())
    ns = f"{{{_XLSX_MAIN_NS}}}"
    rel_attr = f"{{{_XLSX_REL_NS}}}id"
    rels_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        try:
            rroot = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rroot:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    if target.startswith("/"):
                        rels_map[rid] = target.lstrip("/")
                    elif target.startswith("xl/"):
                        rels_map[rid] = target
                    else:
                        rels_map[rid] = f"xl/{target.lstrip('./')}"
        except ET.ParseError:
            pass
    sheets: list[tuple[str, str]] = []
    if "xl/workbook.xml" in names:
        try:
            wroot = ET.fromstring(zf.read("xl/workbook.xml"))
            for sh in wroot.findall(f".//{ns}sheets/{ns}sheet"):
                sname = sh.attrib.get("name") or "Sheet1"
                rid = sh.attrib.get(rel_attr, "")
                path = rels_map.get(rid, "")
                if path in names:
                    sheets.append((sname, path))
        except ET.ParseError:
            pass
    if not sheets:
        for p in sorted(names):
            if p.startswith("xl/worksheets/sheet") and p.endswith(".xml"):
                sheets.append((Path(p).stem, p))
    return sheets


def _xlsx_extract_rows(xml_bytes: bytes, shared_strings: Sequence[str]) -> list[list[str]]:
    """Parse a worksheet XML into a list of dense string rows preserving column indices."""
    ns = f"{{{_XLSX_MAIN_NS}}}"
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []
    rows_out: list[list[str]] = []
    for row_el in root.findall(f".//{ns}sheetData/{ns}row"):
        cells: dict[int, str] = {}
        fallback_col = 0
        for c_el in row_el.findall(f"{ns}c"):
            ref = c_el.attrib.get("r", "")
            col_idx = _xlsx_col_to_index(ref) if ref else fallback_col
            if col_idx < 0:
                col_idx = fallback_col
            fallback_col = col_idx + 1
            ctype = c_el.attrib.get("t", "")
            if ctype == "s":
                v_el = c_el.find(f"{ns}v")
                if v_el is not None and v_el.text:
                    try:
                        val = shared_strings[int(v_el.text)]
                    except (ValueError, IndexError):
                        val = ""
                else:
                    val = ""
            elif ctype == "inlineStr":
                val = "".join(t.text or "" for t in c_el.iter(f"{ns}t"))
            elif ctype == "b":
                v_el = c_el.find(f"{ns}v")
                val = "true" if (v_el is not None and v_el.text == "1") else "false"
            else:
                v_el = c_el.find(f"{ns}v")
                val = v_el.text if (v_el is not None and v_el.text is not None) else ""
            cleaned = _clean_cell(val)
            if cleaned:
                cells[col_idx] = cleaned
        if not cells:
            continue
        max_col = max(cells.keys())
        dense = [cells.get(i, "") for i in range(max_col + 1)]
        rows_out.append(dense)
    return rows_out


def _find_header_and_uid_in_rows(rows: Sequence[Sequence[str]]) -> tuple[int, str]:
    """Locate the real table header row (skipping multi-row banners) and extract UID if present."""
    detected_uid = ""
    best_idx = -1
    best_score = 0
    fallback_idx = -1

    for idx, row in enumerate(rows[:25]):
        non_empty = [c for c in row if c]
        # Look for metadata UID pairs like ("用户 ID", "1253220893")
        if not detected_uid:
            for ci, cell in enumerate(non_empty):
                if cell.lower() in _H_UID and ci + 1 < len(non_empty):
                    cand = non_empty[ci + 1]
                    if re.fullmatch(r"\d{6,15}", cand):
                        detected_uid = cand
                        break
        if len(non_empty) < 3:
            continue
        if fallback_idx < 0:
            fallback_idx = idx
        score = sum(1 for c in non_empty if _norm_header_key(c) in _KNOWN_HEADER_SET)
        if score >= 2 and score > best_score:
            best_score = score
            best_idx = idx

    header_idx = best_idx if best_idx >= 0 else fallback_idx
    return header_idx, detected_uid


def _parse_xlsx_bytes(raw: bytes, source_name: str, detected_uid: str = "") -> list[ExtractedTable]:
    """Zero-dependency pure-stdlib XLSX parser supporting multi-row headers & merged spacer cells."""
    tables: list[ExtractedTable] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return []
    with zf:
        shared_strings = _xlsx_read_shared_strings(zf)
        sheets = _xlsx_list_sheets(zf)
        for sheet_name, sheet_path in sheets:
            raw_rows = _xlsx_extract_rows(zf.read(sheet_path), shared_strings)
            if not raw_rows:
                continue
            header_idx, meta_uid = _find_header_and_uid_in_rows(raw_rows)
            if header_idx < 0 or header_idx >= len(raw_rows):
                continue
            header_raw = raw_rows[header_idx]
            col_indices = [i for i, h in enumerate(header_raw) if h]
            if not col_indices:
                continue
            dict_rows: list[dict[str, str]] = []
            for r in raw_rows[header_idx + 1 :]:
                row_obj = {
                    header_raw[i]: (r[i] if i < len(r) else "")
                    for i in col_indices
                }
                if any(row_obj.values()):
                    dict_rows.append(row_obj)
            row_uid = ""
            if dict_rows:
                uid_cand = _pick(dict_rows[0], _H_UID)
                if re.fullmatch(r"\d{6,15}", uid_cand):
                    row_uid = uid_cand
            uid_found = row_uid or meta_uid or detected_uid or _detect_uid_from_filename(source_name)
            label = f"{source_name}::{sheet_name}" if len(sheets) > 1 else source_name
            tables.append(
                ExtractedTable(
                    source_name=label,
                    headers=[header_raw[i] for i in col_indices],
                    rows=dict_rows,
                    detected_uid=uid_found,
                    raw_row_count=len(dict_rows),
                )
            )
    return tables


def extract_tabular_files(
    files: Sequence[tuple[str, bytes]],
    *,
    _depth: int = 0,
    _budget: dict[str, int] | None = None,
    _parent_uid: str = "",
) -> list[ExtractedTable]:
    """Recursively unpack CSV/TSV/XLSX/ZIP uploads with zip-bomb protection."""
    budget = _budget if _budget is not None else {"files": 0, "bytes": 0}
    out: list[ExtractedTable] = []
    if _depth > MAX_ARCHIVE_DEPTH:
        return out
    for raw_name, payload in files:
        name = Path(raw_name).name
        if not name or name.startswith(".") or name.startswith("__MACOSX"):
            continue
        budget["files"] += 1
        budget["bytes"] += len(payload)
        if budget["files"] > MAX_EXTRACTED_FILES or budget["bytes"] > MAX_EXTRACTED_BYTES:
            break
        lower = name.lower()
        uid_here = _detect_uid_from_filename(name) or _parent_uid
        if lower.endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                    inner_items: list[tuple[str, bytes]] = []
                    for info in zf.infolist():
                        if info.is_dir() or info.filename.startswith("__MACOSX"):
                            continue
                        if info.file_size > MAX_EXTRACTED_BYTES:
                            continue
                        inner_name = Path(info.filename).name
                        if not inner_name or inner_name.startswith("."):
                            continue
                        inner_bytes = zf.read(info)
                        inner_items.append((f"{name}/{inner_name}", inner_bytes))
                    # Preserve full parent/inner display name
                    for disp_name, ib in inner_items:
                        sub_lower = disp_name.lower()
                        if sub_lower.endswith(".zip"):
                            out.extend(
                                extract_tabular_files(
                                    [(disp_name, ib)],
                                    _depth=_depth + 1,
                                    _budget=budget,
                                    _parent_uid=uid_here,
                                )
                            )
                        elif sub_lower.endswith((".csv", ".tsv", ".txt")):
                            out.append(_parse_csv_bytes(ib, disp_name, detected_uid=uid_here))
                        elif sub_lower.endswith(".xlsx"):
                            out.extend(_parse_xlsx_bytes(ib, disp_name, detected_uid=uid_here))
            except zipfile.BadZipFile:
                continue
        elif lower.endswith((".csv", ".tsv", ".txt")):
            out.append(_parse_csv_bytes(payload, name, detected_uid=uid_here))
        elif lower.endswith(".xlsx"):
            out.extend(_parse_xlsx_bytes(payload, name, detected_uid=uid_here))
    return out
