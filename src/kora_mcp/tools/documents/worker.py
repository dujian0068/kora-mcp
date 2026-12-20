"""Single-use parser. Read only an inherited file descriptor and never resolve URLs."""

import io
import json
import os
import re
import sys
from hashlib import sha256
from xml.etree.ElementTree import TreeBuilder
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

MAX_BYTES = 10 * 1024 * 1024
_MAX_XML = 8 * 1024 * 1024
_MAX_TEXT = 2_000_000


class _Failure(Exception):
    pass


def _limit(exceeded: bool):
    if exceeded:
        raise _Failure("DOCUMENT_TOO_LARGE")


def _pdf(data, page):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise _Failure("DOCUMENT_ENCRYPTED")
    count = len(reader.pages)
    _limit(count > 2000)
    if not count:
        raise _Failure("DOCUMENT_DAMAGED")
    if page > count:
        raise _Failure("INVALID_ARGUMENT")
    text = reader.pages[page - 1].extract_text().strip()
    if not text:
        raise _Failure("OCR_REQUIRED")
    return {"page": page, "page_count": count}, text


_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_ALTERNATE = _MC + "AlternateContent"
_CHOICE = _MC + "Choice"
_FALLBACK = _MC + "Fallback"
# These formats expose ordinary Word paragraphs inside text boxes.
_WORD_TEXT_NAMESPACES = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
    "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
    "urn:schemas-microsoft-com:vml",
}


class _WordTreeBuilder(TreeBuilder):
    """Expose only the first supported Choice or the Fallback to all Word readers."""

    def __init__(self):
        super().__init__()
        self.bindings = {}
        self.selected = []
        self.skipping = 0

    # Requires lists prefixes in scope at the Choice, including local rebindings.
    def start_ns(self, prefix, uri):
        self.bindings.setdefault(prefix, []).append(uri in _WORD_TEXT_NAMESPACES)

    def end_ns(self, prefix):
        self.bindings[prefix].pop()
        if not self.bindings[prefix]:
            del self.bindings[prefix]

    def start(self, tag, attrs):
        if self.skipping:
            self.skipping += 1
        elif tag == _ALTERNATE:
            self.selected.append(False)
        elif tag in (_CHOICE, _FALLBACK):
            if not self.selected:
                raise _Failure("DOCUMENT_DAMAGED")
            requires = attrs.get("Requires", "").split()
            supported = tag == _FALLBACK or (bool(requires) and all(
                prefix in self.bindings and self.bindings[prefix][-1] for prefix in requires
            ))
            if self.selected[-1] or not supported:
                self.skipping = 1
            else:
                self.selected[-1] = True
        else:
            return super().start(tag, attrs)

    def data(self, text):
        if not self.skipping:
            super().data(text)

    def end(self, tag):
        if self.skipping:
            self.skipping -= 1
        elif tag == _ALTERNATE:
            self.selected.pop()
        elif tag not in (_CHOICE, _FALLBACK):
            return super().end(tag)


def _xml(archive, name, expected):
    from defusedxml import ElementTree

    info = archive.getinfo(name)
    _limit(info.file_size > _MAX_XML)
    if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise _Failure("DOCUMENT_DAMAGED")
    with archive.open(info) as stream:
        data = stream.read(_MAX_XML + 1)
    _limit(len(data) > _MAX_XML)
    target = _WordTreeBuilder() if name.startswith("word/") else TreeBuilder()
    parser = ElementTree.DefusedXMLParser(target=target, forbid_dtd=True)
    parser.feed(data)
    root = parser.close()
    if root.tag.rsplit("}", 1)[-1] != expected:
        raise _Failure("DOCUMENT_DAMAGED")
    return root


def _heading(name):
    match = re.fullmatch(r"(?:heading|标题) *([1-9])", name, re.I)
    return int(match[1]) if match else None


def _property(element, ns, path):
    target = element.find(path)
    return target.get(ns + "val", "") if target is not None else ""


def _outline(element, ns):
    """None means inherit. Word's explicit body level (9) cancels inherited headings."""
    raw = _property(element, ns, f"{ns}pPr/{ns}outlineLvl")
    if not raw:
        return None
    level = int(raw)
    if not 0 <= level <= 9:
        raise _Failure("DOCUMENT_DAMAGED")
    return 0 if level == 9 else level + 1


def _style_levels(archive, ns):
    if "word/styles.xml" not in archive.namelist():
        return {}
    levels, parents = {}, {}
    for style in _xml(archive, "word/styles.xml", "styles").iterfind(ns + "style"):
        key = style.get(ns + "styleId")
        if not key or style.get(ns + "type", "paragraph") != "paragraph":
            continue
        level = _outline(style, ns)
        if level is None:
            level = _heading(_property(style, ns, ns + "name")) or _heading(key)
        if level is None:
            parents[key] = _property(style, ns, ns + "basedOn")
        else:
            levels[key] = level

    # Resolve each chain once, without recursion. A missing parent or an unresolvable
    # cycle contributes no heading level. Explicit paragraph settings still apply.
    for style_id in parents:
        if style_id in levels:
            continue
        key = style_id
        path = set()
        while key in parents and key not in levels and key not in path:
            path.add(key)
            key = parents[key]
        level = levels.get(key, 0)
        for child in path:
            levels[child] = level
    return levels


def _paragraph(p, ns):
    # A text box can contain paragraphs nested in a parent paragraph. Descend
    # into each exactly once, preserving the order of runs and explicit breaks.
    values = []
    controls = {
        ns + "tab": "\t", ns + "ptab": "\t", ns + "br": "\n", ns + "cr": "\n",
        ns + "noBreakHyphen": "\u2011",
    }
    nodes = [p]
    while nodes:
        node = nodes.pop()
        if node.tag == ns + "t":
            values.append(node.text or "")
        elif node.tag in controls:
            values.append(controls[node.tag])
        else:
            nodes.extend(c for c in reversed(node) if c.tag != ns + "p")
    return "".join(values).strip()


def _scoped_paragraphs(body, ns):
    """Yield paragraphs in document order, with an end marker for each text box."""
    paragraph, box = ns + "p", ns + "txbxContent"
    stack = [(body, iter(body))]
    while stack:
        scope, children = stack[-1]
        node = next(children, None)
        if node is None:
            stack.pop()
            if stack and scope is not stack[-1][0]:
                yield scope, None
            continue
        if node.tag == paragraph:
            yield scope, node
        if len(node):
            stack.append((node if node.tag == box else scope, iter(node)))


def _docx(archive, section):
    document = _xml(archive, "word/document.xml", "document")
    ns = document.tag[:-len("document")]
    body = document.find(ns + "body")
    if body is None:
        raise _Failure("DOCUMENT_DAMAGED")

    styles = _style_levels(archive, ns) if section is not None else {}

    lines = []
    # Include boxes anchored in a selected section. A box has its own outline,
    # so only a heading in the selected scope can close the section.
    selected = body if section is None else None
    level = None
    size = 0
    for scope, p in _scoped_paragraphs(body, ns):
        if p is None:
            if selected is scope:
                selected = None
            continue
        line = _paragraph(p, ns)
        if section is not None:
            heading = _outline(p, ns)
            if heading is None:
                style = _property(p, ns, f"{ns}pPr/{ns}pStyle")
                heading = styles[style] if style in styles else _heading(style)
            if heading and line == section:
                if level is not None:  # Ambiguous duplicate heading.
                    raise _Failure("INVALID_ARGUMENT")
                selected, level = scope, heading
            elif heading and selected is scope and heading <= level:
                selected = None
        if selected is not None and line:
            size += len(line) + bool(lines)
            _limit(size > _MAX_TEXT)
            lines.append(line)
    if section is not None and level is None:
        raise _Failure("INVALID_ARGUMENT")
    return {"section": section}, "\n".join(lines)


def _worksheet(archive, name):
    workbook = _xml(archive, "xl/workbook.xml", "workbook")
    sheets = workbook.findall("{*}sheets/{*}sheet")
    if not sheets:
        raise _Failure("DOCUMENT_DAMAGED")
    rels = _xml(archive, "xl/_rels/workbook.xml.rels", "Relationships")
    by_id = {}
    for rel in rels.iterfind("{*}Relationship"):
        rel_id = rel.attrib["Id"]
        if rel_id in by_id:
            raise _Failure("DOCUMENT_DAMAGED")
        by_id[rel_id] = rel
    for sheet in sheets:
        sheet_name = sheet.attrib["name"]
        if name is not None and sheet_name != name:
            continue
        if not 1 <= len(sheet_name) <= 31:
            raise _Failure("DOCUMENT_DAMAGED")
        rel_id = next(v for k, v in sheet.attrib.items() if k.endswith("}id"))
        rel = by_id[rel_id]
        if rel.get("TargetMode", "Internal") != "Internal":
            raise _Failure("DOCUMENT_DAMAGED")
        if rel.attrib["Type"].endswith("/worksheet"):
            break
        if name is not None:
            raise _Failure("DOCUMENT_UNSUPPORTED")
    else:
        raise _Failure("INVALID_ARGUMENT" if name is not None else "DOCUMENT_UNSUPPORTED")
    path = rel.attrib["Target"]
    path = path[1:] if path.startswith("/") else "xl/" + path
    if not re.fullmatch(r"xl/worksheets/[a-zA-Z0-9_.-]+\.xml", path):
        raise _Failure("DOCUMENT_DAMAGED")
    return sheet_name, _xml(archive, path, "worksheet")


def _rich_text(element):
    if element is None:
        return ""
    # Shared <si> and inline <is> strings both hold text in t or r/t. The t
    # under rPh is a pronunciation guide, not part of the cell value.
    ns = element.tag[:-2]
    values = []
    for child in element:
        if child.tag == ns + "t":
            values.append(child.text or "")
        elif child.tag == ns + "r":
            values.extend(t.text or "" for t in child.iterfind(ns + "t"))
    return "".join(values)


def _value(cell, strings):
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        return _rich_text(cell.find("{*}is"))
    raw = cell.findtext("{*}v")
    if raw is None or raw == "":
        # Never evaluate a formula, even if there is no cached result.
        return "[公式未缓存]" if cell.find("{*}f") is not None else ""
    if kind == "s":
        index = int(raw)
        if index < 0:
            raise _Failure("DOCUMENT_DAMAGED")
        return strings[index]
    if kind == "b":
        return {"1": "TRUE", "0": "FALSE"}[raw]
    return raw


def _column(ref, row):
    match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", ref)
    if not match or int(match[2]) != row:
        raise _Failure("DOCUMENT_DAMAGED")
    column = 0
    for char in match[1]:
        column = column * 26 + ord(char) - ord("A") + 1
    return column


def _xlsx(archive, sheet):
    name, worksheet = _worksheet(archive, sheet)
    strings = []
    if "xl/sharedStrings.xml" in archive.namelist():
        table = _xml(archive, "xl/sharedStrings.xml", "sst")
        strings = [_rich_text(item) for item in table.findall("{*}si")]

    # Sparse rows retain their original numbers. Empty cells keep column positions.
    lines = []
    size = previous = 0
    for row in worksheet.iterfind("{*}sheetData/{*}row"):
        number = int(row.get("r", previous + 1))
        if not previous < number <= 1_048_576:
            raise _Failure("DOCUMENT_DAMAGED")
        previous = number
        fields = [str(number)]
        for cell in row.iterfind("{*}c"):
            ref = cell.get("r")
            column = _column(ref, number) if ref else len(fields)
            if not len(fields) <= column <= 16384:
                raise _Failure("DOCUMENT_DAMAGED")
            value = _value(cell, strings)
            size += column - len(fields) + 1 + len(value)
            _limit(size > _MAX_TEXT)
            fields.extend([""] * (column - len(fields)))
            fields.append(value.replace("\t", " ").replace("\r", " ").replace("\n", " "))
        if len(fields) > 1:
            size += len(fields[0]) + 1
            _limit(size > _MAX_TEXT)
            lines.append("\t".join(fields))
    return {"sheet": name}, "\n".join(lines)


def _office(data, kind, selector):
    # Password-protected Office packages commonly use an OLE container.
    if data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise _Failure("DOCUMENT_ENCRYPTED")
    with ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        _limit(len(entries) > 2000 or sum(i.file_size for i in entries) > 32 * 1024 * 1024)
        if any(i.flag_bits & 1 for i in entries):
            raise _Failure("DOCUMENT_ENCRYPTED")
        if len(entries) != len(set(archive.namelist())):
            raise _Failure("DOCUMENT_DAMAGED")
        return _docx(archive, selector) if kind == "docx" else _xlsx(archive, selector)


def _parse(data, kind, selector, offset, max_chars):
    _limit(len(data) > MAX_BYTES)
    if kind == "pdf":
        source, text = _pdf(data, selector or 1)
    else:
        source, text = _office(data, kind, selector)
    _limit(len(text) > _MAX_TEXT)
    end = offset + max_chars
    return {**source, "text": text[offset:end],
            "next_offset": end if end < len(text) else None}


def _limit_process():
    import resource

    def cap(key, maximum):
        soft, hard = resource.getrlimit(key)
        resource.setrlimit(key, (min(soft, maximum) if soft != resource.RLIM_INFINITY else maximum, hard))

    cap(resource.RLIMIT_CPU, 8)
    # macOS doesn't reliably support RLIMIT_AS. File, XML, output, CPU and
    # parent-enforced wall-time limits apply on all supported platforms.
    if sys.platform.startswith("linux"):
        cap(resource.RLIMIT_AS, 512 * 1024 * 1024)


if __name__ == "__main__":
    _limit_process()
    options = json.load(sys.stdin)
    with os.fdopen(options.pop("fd"), "rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    try:
        result = _parse(data, **options)
    except _Failure as exc:
        result = {"error": exc.args[0]}
    except (MemoryError, RecursionError):
        result = {"error": "DOCUMENT_TOO_LARGE"}
    except Exception:
        result = {"error": "DOCUMENT_DAMAGED"}
    # A replaced file may no longer contain the old selection. Its digest lets
    # the parent report a stale cursor before interpreting the parser response.
    result["content_id"] = sha256(data).hexdigest()
    print(json.dumps(result))
