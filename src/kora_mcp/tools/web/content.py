"""Extract reading text without loading linked resources or rendering HTML."""

import codecs
import re
from html import escape
from html.parser import HTMLParser
from io import StringIO

from kora_mcp.core.errors import ToolError

_HTML = {"text/html", "application/xhtml+xml"}
_MARKDOWN = {"text/markdown", "text/x-markdown"}
_CHARSETS = {
    "utf-8": "utf-8-sig", "utf8": "utf-8-sig", "utf-8-sig": "utf-8-sig",
    "utf-16": "utf-16", "utf-16le": "utf-16-le", "utf-16be": "utf-16-be",
    "gb2312": "gb18030", "gbk": "gb18030", "gb18030": "gb18030", "big5": "big5",
    "us-ascii": "ascii", "ascii": "ascii", "iso-8859-1": "latin-1",
    "latin1": "latin-1", "windows-1252": "cp1252", "shift-jis": "shift_jis",
}
_CHARSET = re.compile(r'''\bcharset\s*=\s*["']?([\w.-]+)''', re.I | re.ASCII)


def _decode(body: bytes, content_type: str, html: bool) -> str:
    # Never give an untrusted label directly to Python's codec registry.
    if body.startswith(codecs.BOM_UTF8):
        encoding = "utf-8-sig"
    elif body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    else:
        match = _CHARSET.search(content_type)
        if not match and html:
            header = body[:4096].decode("ascii", "ignore")
            for meta in re.finditer(r"<meta\b[^>]*>", header, re.I):
                match = _CHARSET.search(meta[0])
                if match:
                    break
        encoding = _CHARSETS.get(match[1].lower().replace("_", "-")) if match else "utf-8"
        if not encoding:
            raise ToolError("UNSUPPORTED_CONTENT", "不支持网页声明的字符编码。")
    try:
        text = body.decode(encoding)
    except UnicodeError:
        raise ToolError("CONTENT_INVALID", "无法按网页声明的字符编码读取正文。") from None
    if "\x00" in text:
        raise ToolError("CONTENT_INVALID", "网页包含无效的文本数据。")
    return text


_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_SKIP = set("script style noscript template svg canvas iframe object nav footer aside form button dialog".split())
_BLOCKS = set("address article blockquote br dd div dl dt figure figcaption header hr li main ol p "
              "pre section table tr ul".split())
_HEAD = set("base link meta noscript script style template title".split())
_HEADINGS = {f"h{i}": "#" * i + " " for i in range(1, 7)}
_PREFIX = {**_HEADINGS, "li": "- ", "blockquote": "> "}
_CHROME = {"nav", "navbar", "navigation", "menu", "sidebar", "breadcrumb", "breadcrumbs", "footer",
           "related-articles", "related-posts", "related-links", "recommendations"}
_DEFINITIONS = {"dt", "dd"}
_CELLS = {"th", "td"}
_GROUPS = {"thead", "tbody", "tfoot"}
_TABLE_TAGS = _CELLS | _GROUPS | {"tr"}
_ENDS_PARAGRAPH = set("address article aside blockquote dd details dialog dir div dl dt fieldset figcaption "
                      "figure footer form header hgroup hr li listing main menu nav ol p pre search section "
                      "table ul".split()) | _HEADINGS.keys()
_PARAGRAPH_BOUNDARIES = set("applet button caption html math object svg table td template th".split())
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})([^\r\n]*)")
_ATX_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+")


def _hidden(tag, attrs):
    if tag in _SKIP or "hidden" in attrs or (attrs.get("aria-hidden") or "").lower() == "true":
        return True
    if (attrs.get("role") or "").lower() in {"navigation", "menu", "contentinfo", "banner", "complementary"}:
        return True
    style = (attrs.get("style") or "").lower()
    if re.search(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", style):
        return True
    labels = f'{attrs.get("id", "")} {attrs.get("class", "")}'.lower().split()
    return not _CHROME.isdisjoint(labels)


def _format_code(text: str, markdown: bool, block: bool) -> str:
    if not markdown:
        return text
    # A fence inside a sample must not terminate the enclosing Markdown block.
    longest = max((m.end() - m.start() for m in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3 if block else 1, longest + 1)
    if block:
        newline = "" if text.endswith("\n") else "\n"
        return f"{fence}\n{text}{newline}{fence}"
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _render(parts):
    """Normalize prose only. A tuple is a complete preformatted block."""
    paragraphs, prose = [], []

    def flush():
        paragraphs.extend(line.strip() for line in "".join(prose).splitlines() if line.strip())
        prose.clear()

    for part in parts:
        if isinstance(part, tuple):
            flush()
            paragraphs.append(part[0])
        else:
            prose.append(part)
    flush()
    return "\n\n".join(paragraphs)


class _Reader(HTMLParser):
    """Track visible regions in one pass. Prefer semantic content over page chrome."""

    def __init__(self, markdown: bool):
        super().__init__()
        self.markdown = markdown
        self.stack = [("", "body")]
        self.parts = {"title": [], "main": [], "body": []}
        self.heading_depth = None
        self.heading = {"main": [], "body": []}
        self.prefix = {}
        self.code_depth = None
        self.code = []

    def _close_from(self, index):
        # Both optional and explicit end tags emit the same separators.
        while len(self.stack) > index:
            depth = len(self.stack)
            tag, region = self.stack.pop()
            if self.heading_depth == depth:
                self.heading_depth = None
            if region not in self.parts:
                continue
            if self.code_depth:
                if self.code_depth == depth:
                    raw = "".join(self.code).replace("\r\n", "\n").replace("\r", "\n")
                    block = tag == "pre" or "\n" in raw
                    if raw.strip():
                        code = _format_code(raw, self.markdown, block)
                        if not block and region in self.prefix:
                            code = self.prefix.pop(region) + code
                        self.parts[region].append((code,) if block else code)
                    self.code.clear()
                    self.code_depth = None
                continue
            if tag in _PREFIX:
                self.prefix.pop(region, None)
            if tag in _BLOCKS or tag in _HEADINGS:
                self.parts[region].append("\n")
            elif tag in _CELLS:
                self.parts[region].append(" ")

    def _close_table_items(self, tag):
        # Stop at the nearest table. A nested table starts its own row/cell scope.
        for i in range(len(self.stack) - 1, 0, -1):
            entry = self.stack[i][0]
            if entry == "table":
                return
            if entry in _CELLS:
                self._close_from(i)
                if tag in _CELLS:
                    return
            elif entry == "tr":
                if tag in _CELLS:
                    return
                self._close_from(i)
                if tag == "tr":
                    return
            elif entry in _GROUPS:
                if tag in _GROUPS:
                    self._close_from(i)
                return

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in _TABLE_TAGS:
            self._close_table_items(tag)
        if tag in _DEFINITIONS:
            # A new term or description ends its preceding sibling, including
            # inline descendants. Nested lists keep the outer item's visibility.
            for i in range(len(self.stack) - 1, 0, -1):
                entry = self.stack[i][0]
                if entry == "dl" or entry in _PARAGRAPH_BOUNDARIES:
                    break
                if entry in _DEFINITIONS:
                    self._close_from(i)
                    break
        if tag in _ENDS_PARAGRAPH:
            # A closing </p> can be omitted before a block. Inline descendants
            # also end here, but a paragraph outside this scope stays open.
            for i in range(len(self.stack) - 1, 0, -1):
                entry = self.stack[i][0]
                if entry in _PARAGRAPH_BOUNDARIES:
                    break
                if entry == "p":
                    self._close_from(i)
                    break
        parent, region = self.stack[-1]
        if (parent == "head" and tag not in _HEAD) or parent == tag == "li":
            self._close_from(len(self.stack) - 1)
            region = self.stack[-1][1]
        if region == "skip" or _hidden(tag, attrs):
            region = "skip"
        elif tag in {"title", "head"}:
            region = tag
        # Only explicit main landmarks supersede other visible content. A page
        # may have several articles or just one short related-story card.
        elif tag == "main" or (attrs.get("role") or "").lower() == "main":
            region = "main"
        elif tag == "header" and region == "body" and not any(t == "article" for t, _ in self.stack):
            region = "skip"

        if tag not in _VOID:
            if len(self.stack) >= 128:
                raise ToolError("CONTENT_TOO_LARGE", "网页嵌套层数超限。")
            self.stack.append((tag, region))
        if region in self.parts:
            if self.code_depth:
                if tag == "br":
                    self.code.append("\n")
                return
            if tag in {"pre", "code"} and region != "title":
                self.code_depth = len(self.stack)
                return
            if tag in _BLOCKS or tag in _HEADINGS:
                self.parts[region].append("\n")
            if self.markdown and tag in _PREFIX:
                self.prefix[region] = _PREFIX[tag]
            if tag == "h1" and region in self.heading and not self.heading[region]:
                self.heading_depth = len(self.stack)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            entry = self.stack[i][0]
            if entry == "dl" and tag in _DEFINITIONS:
                return
            if entry == "table" and tag in _TABLE_TAGS:
                return
            if entry == tag:
                self._close_from(i)
                return

    def handle_data(self, data):
        region = self.stack[-1][1]
        if region not in self.parts:
            return
        if self.heading_depth and region in self.heading:
            self.heading[region].append(re.sub(r"\s+", " ", data))
        if self.code_depth:
            self.code.append(data)
            return
        text = re.sub(r"\s+", " ", data)
        if self.markdown and region != "title":
            text = escape(text, quote=False)
            if region in self.prefix and text.strip():
                text = self.prefix.pop(region) + text.lstrip()
        self.parts[region].append(text)

    def result(self):
        self._close_from(1)
        title = "".join(self.parts["title"]).strip()
        for region in ("main", "body"):
            text = _render(self.parts[region])
            if text:
                heading = "".join(self.heading[region]).strip() or "".join(self.heading["body"]).strip()
                return title or heading, text
        return title, ""


def _markdown_content(text: str, markdown: bool) -> tuple[str, str]:
    """Apply prose transformations outside fenced code, preserving line endings."""
    result = StringIO()
    fence = title = ""
    for line in StringIO(text, newline=""):
        marker = _FENCE.match(line)
        if fence:
            # A closer must use the same character, be at least as long as
            # the opener, and have nothing but horizontal space after it.
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
        else:
            heading = _ATX_HEADING.match(line)
            if heading:
                title = title or line[heading.end():].strip()
                if not markdown:
                    line = line[heading.end():]
            if markdown:
                line = escape(line, quote=False)
        result.write(line)
    return title, result.getvalue()


def extract_content(body: bytes, content_type: str, format: str) -> tuple[str, str]:
    """Return a title and the complete text before the caller slices a page."""
    if format not in {"text", "markdown"}:
        raise ToolError("INVALID_ARGUMENT", "需要 text 或 markdown 格式。")
    if len(body) > 2 * 1024 * 1024:
        raise ToolError("CONTENT_TOO_LARGE", "网页体积超过 2 MiB。")
    mime = content_type.partition(";")[0].strip().lower()
    if mime not in _HTML | _MARKDOWN | {"text/plain"}:
        raise ToolError("UNSUPPORTED_CONTENT", "只支持 HTML、纯文本和 Markdown 网页。")
    text = _decode(body, content_type, mime in _HTML)
    title = ""
    if mime in _HTML:
        if text.count("<") > 50_000 or re.search(r"<[A-Za-z][^<>]{65536}", text):
            raise ToolError("CONTENT_TOO_LARGE", "网页标签数量或长度超限。")
        reader = _Reader(format == "markdown")
        try:
            reader.feed(text)
            reader.close()
        except (ValueError, AssertionError):
            raise ToolError("CONTENT_INVALID", "无法解析网页结构。") from None
        title, text = reader.result()
    elif mime in _MARKDOWN:
        title, text = _markdown_content(text, format == "markdown")
    elif format == "markdown":
        text = escape(text, quote=False)
    if len(text) > 4 * 1024 * 1024:
        raise ToolError("CONTENT_TOO_LARGE", "提取后的网页正文超过 4 Mi 字符。")
    if not text.strip():
        raise ToolError("CONTENT_INVALID", "网页没有可读取的正文。")
    return title[:512], text
