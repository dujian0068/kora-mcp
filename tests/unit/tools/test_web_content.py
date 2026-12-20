"""Offline fixtures for the web_fetch reading view."""

import codecs
import unittest

from kora_mcp.core.errors import ToolError
from kora_mcp.tools.web.content import extract_content


class ReadingViewTests(unittest.TestCase):
    def test_main_article_chinese_paragraphs_and_navigation(self):
        page = """
        <head><title> 研究 &amp; 公告 </title><style>unused</style></head>
        <body>
          <p>正文外的广告</p>
          <main>
            <nav><a href="/">首页</a></nav>
            <article>
              <header><h1>研究公告</h1></header>
              <div role="navigation"><b>更多</b></div>
              <p>第一段：<strong>结果</strong>发布。</p>
              <template><p>模板</p></template><section hidden>隐藏</section>
              <div aria-hidden="true">标签</div><script>run()</script>
              <p style="color: red; display: none !important">弹窗</p>
              <aside>侧栏</aside><p>第二段 &lt; 3</p>
            </article>
            <footer>页脚</footer>
          </main>
        </body>
        """
        title, text = extract_content(page.encode(), "Text/HTML; CHARSET=\"UTF-8\"", "text")
        self.assertEqual(title, "研究 & 公告")
        self.assertEqual(text, "研究公告\n\n第一段：结果发布。\n\n第二段 < 3")

    def test_visible_html_without_main_or_title(self):
        page = """
        <div class="navbar sticky">首页</div><div id="menu">菜单</div>
        <h1><span>第一</span>季度<em>报告</em></h1>
        <ul><li><p>摘要</p></li><li>明细</li></ul>
        <blockquote>见附录</blockquote>
        <p>&lt;img onerror=run()&gt;<a href="javascript:run()">链接</a></p>
        """
        title, text = extract_content(page.encode(), "application/xhtml+xml", "markdown")
        self.assertEqual(title, "第一季度报告")
        self.assertEqual(text, "# 第一季度报告\n\n- 摘要\n\n- 明细\n\n> 见附录\n\n&lt;img onerror=run()&gt;链接")

    def test_implicit_paragraph_end_tags_and_table_boundaries(self):
        page = "<head><meta charset=utf-8><p>段一<p>段二<br>补充<table><tr><td>甲</td><td>乙</td></tr></table>"
        _, text = extract_content(page.encode(), "text/html", "text")
        self.assertEqual(text, "段一\n\n段二\n\n补充\n\n甲 乙")

    def test_block_implicitly_ends_hidden_paragraph_and_its_inline_children(self):
        for fmt in ("text", "markdown"):
            for tag in ("div", "section", "article", "h2", "p"):
                with self.subTest(fmt=fmt, tag=tag):
                    page = ("<main><p>一</p><p hidden>隐藏<span>也隐藏"
                            f"<{tag}>收入 123</{tag}><p>二</main>")
                    prefix = "## " if tag == "h2" and fmt == "markdown" else ""
                    self.assertEqual(extract_content(page.encode(), "text/html", fmt)[1],
                                     f"一\n\n{prefix}收入 123\n\n二")

    def test_implicit_paragraph_end_does_not_escape_hidden_container(self):
        page = ("<main><section hidden><p>隐藏<div>隐藏</div></section>"
                "<p hidden>隐藏<br>仍隐藏<template><div>模板</div></template>隐藏"
                "<div>公开</div></main>")
        for fmt in ("text", "markdown"):
            self.assertEqual(extract_content(page.encode(), "text/html", fmt), ("", "公开"))

    def test_optional_cell_and_row_end_tags_do_not_merge_numbers(self):
        for fmt in ("text", "markdown"):
            for cells in ("<td>120<td>89", "<th>120<td>89", "<td>120<th>89",
                          "<th>120<th>89", "<td>120</td><td>89</td>"):
                with self.subTest(fmt=fmt, cells=cells):
                    page = f"<main><table><tr>{cells}</table></main>"
                    self.assertEqual(extract_content(page.encode(), "text/html", fmt)[1], "120 89")
            rows = [f"{i} {i + 1}" for i in range(64)]
            page = "<table>" + "".join(f"<tr><td>{i}<td>{i + 1}" for i in range(64)) + "</table>"
            self.assertEqual(extract_content(page.encode(), "text/html", fmt)[1], "\n\n".join(rows))

    def test_implicit_closing_stops_at_the_innermost_table(self):
        page = ("<table><thead><tr><th>甲<th>乙<tbody><tr><td>12<td>34"
                "<table><tr><td>1<td>2<tr><td>3<td>4</table>56<td>78"
                "<tfoot><tr><td>90<td>100</table>")
        for fmt in ("text", "markdown"):
            self.assertEqual(extract_content(page.encode(), "text/html", fmt)[1],
                             "甲 乙\n\n12 34\n\n1 2\n\n3 4\n\n56 78\n\n90 100")

    def test_standalone_related_article_cannot_displace_the_body(self):
        page = ("<body><h1>本期收入</h1><p>同比增长 20%</p>"
                "<section><article>相关阅读</article></section></body>")
        for fmt in ("text", "markdown"):
            title, text = extract_content(page.encode(), "text/html", fmt)
            self.assertEqual(title, "本期收入")
            self.assertIn("同比增长 20%", text)
        page = ('<body>正文<section class="related-articles"><article>推荐</article></section>'
                '<div>结论</div></body>')
        self.assertEqual(extract_content(page.encode(), "text/html", "text")[1], "正文\n\n结论")

    def test_main_and_multiple_articles(self):
        page = ("<article><header><h1>标题甲</h1></header><p>内容甲</p></article>"
                "<article><h2>标题乙</h2><p>内容乙</p></article>")
        self.assertEqual(extract_content(page.encode(), "text/html", "text"),
                         ("标题甲", "标题甲\n\n内容甲\n\n标题乙\n\n内容乙"))
        for main in ("<main><h1>重点</h1><article>公告</article></main>",
                     '<div role="main"><h1>重点</h1><p>公告</p></div>'):
            self.assertEqual(extract_content((page + main).encode(), "text/html", "text"),
                             ("重点", "重点\n\n公告"))

    def test_preformatted_text_preserves_indentation_empty_lines_and_escaped_syntax(self):
        page = ("<main><p>示例</p><pre><code>if n &lt; 3:\n    <span>send()</span>"
                "\n\nfinish()</code></pre><p>结束</p></main>")
        code = "if n < 3:\n    send()\n\nfinish()"
        self.assertEqual(extract_content(page.encode(), "text/html", "text")[1],
                         f"示例\n\n{code}\n\n结束")
        self.assertEqual(extract_content(page.encode(), "text/html", "markdown")[1],
                         f"示例\n\n```\n{code}\n```\n\n结束")
        aligned = "<pre>   A   B<br>   1   2\n</pre>"
        self.assertEqual(extract_content(aligned.encode(), "text/html", "text")[1], "   A   B\n   1   2\n")

    def test_multiline_and_inline_code_choose_unambiguous_fences(self):
        page = "<p>使用 <code>a  b</code> 命令</p><code>```\n  a\n```</code>"
        self.assertEqual(extract_content(page.encode(), "text/html", "text")[1],
                         "使用 a  b 命令\n\n```\n  a\n```")
        self.assertEqual(extract_content(page.encode(), "text/html", "markdown")[1],
                         "使用 `a  b` 命令\n\n````\n```\n  a\n```\n````")

    def test_text_and_markdown(self):
        plain = "  保留缩进\r\n\n正文\n"
        self.assertEqual(extract_content(plain.encode(), "text/plain", "text"), ("", plain))
        markdown = "# 标题\n\n段落<script>bad()</script>"
        self.assertEqual(extract_content(markdown.encode(), "text/markdown", "markdown"),
                         ("标题", "# 标题\n\n段落&lt;script&gt;bad()&lt;/script&gt;"))
        self.assertEqual(extract_content(b"# Title\n\nText", "text/x-markdown", "text"),
                         ("Title", "Title\n\nText"))

    def test_native_markdown_fences_keep_code_and_ignore_commented_headings(self):
        for fence in ("````", "~~~~"):
            with self.subTest(fence=fence):
                code = (f"  {fence}python\r\n# 注释\r\nif n < 3 and (n & 1):\r\n    run()\r\n"
                        f"{fence[:-1]}\r\n{fence} extra\r\n# 仍是注释\r\n {fence}{fence} \t\r\n")
                page = (code + "# 正文标题\n段落 < 3 & 4").encode()
                self.assertEqual(extract_content(page, "text/markdown", "text"),
                                 ("正文标题", code + "正文标题\n段落 < 3 & 4"))
                self.assertEqual(extract_content(page, "text/x-markdown", "markdown"),
                                 ("正文标题", code + "# 正文标题\n段落 &lt; 3 &amp; 4"))

    def test_native_markdown_unterminated_fence_keeps_the_rest_as_code(self):
        code = "```python\n~~~\n# 注释\nreturn left < right"
        for fmt in ("text", "markdown"):
            self.assertEqual(extract_content(code.encode(), "text/markdown", fmt), ("", code))

    def test_encoding_declarations_and_bom_precedence(self):
        for data, header in [
            ('<meta charset="gbk"><p>你好</p>'.encode("gbk"), "text/html"),
            ('<meta http-equiv="Content-Type" content="text/html;charset=GB2312"><p>你好</p>'.encode("gb2312"),
             "text/html"),
            ("<meta charset=gbk><p>你好</p>".encode(), "text/html; charset=UTF-8"),
            ("你好".encode("big5"), "text/plain; charset=big5"),
            ("你好".encode("utf-16"), "text/plain"),
            (codecs.BOM_UTF8 + "你好".encode(), "text/plain; charset=GBK"),
        ]:
            with self.subTest(data=data):
                self.assertEqual(extract_content(data, header, "text"), ("", "你好"))

    def test_invalid_content_has_stable_errors(self):
        for code, body, mime, output in [
            ("CONTENT_INVALID", b"<script>secret</script><nav>secret</nav>", "text/html", "text"),
            ("CONTENT_INVALID", b"\xffsecret", "text/plain; charset=utf-8", "text"),
            ("CONTENT_INVALID", b"\0secret", "text/html", "text"),
            ("UNSUPPORTED_CONTENT", b"secret", "text/plain; charset=unicode_escape", "text"),
            ("UNSUPPORTED_CONTENT", b"secret", "application/octet-stream", "text"),
            ("INVALID_ARGUMENT", b"secret", "text/plain", "html"),
        ]:
            with self.subTest(mime=mime), self.assertRaises(ToolError) as caught:
                extract_content(body, mime, output)
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn("secret", caught.exception.message)

    def test_byte_character_and_structural_limits(self):
        body = b"a" * (2 * 1024 * 1024)
        self.assertEqual(extract_content(body, "text/html", "text")[1], body.decode())
        title, _ = extract_content(b"<title>" + b"a" * 513 + b"</title>text", "text/html", "text")
        self.assertEqual(len(title), 512)
        for data, mime in [
            (body + b"a", "text/plain"),
            (b"&" * (1024 * 1024), "text/plain"),
            (b"<div>" * 128, "text/html"),
            (b"<hr>" * 50001, "text/html"),
            (b"<p " + b"a" * 65536 + b">", "text/html"),
        ]:
            with self.subTest(length=len(data)), self.assertRaises(ToolError) as caught:
                extract_content(data, mime, "markdown")
            self.assertEqual(caught.exception.code, "CONTENT_TOO_LARGE")
