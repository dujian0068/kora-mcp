"""Phase 2 document tool. All files are generated offline within a temporary directory."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from kora_mcp import local
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError
from kora_mcp.tools.documents import parse as documents
from tests.support.documents import compatibility_docx, docx, pdf, styled_docx, xlsx


@unittest.skipUnless(os.name == "posix", "Document directory isolation requires POSIX")
class DocumentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, MCP_DOCUMENT_ROOT=str(self.root)))

    async def parse(self, ref, **options):
        return numbers.loads(await local.invoke("documents.parse", {"document_ref": ref, **options}))

    async def block(self, ref, **options):
        response = await self.parse(ref, **options)
        self.assertEqual(set(response), {"blocks", "truncated", "next_cursor"})
        self.assertFalse(response["truncated"])
        self.assertIsNone(response["next_cursor"])
        self.assertEqual(len(response["blocks"]), 1)
        block = response["blocks"][0]
        self.assertEqual(block["document_ref"], ref)
        self.assertNotIn("content_id", block)
        return block

    async def error(self, code, ref, **options):
        with self.assertRaises(ToolError) as caught:
            await self.parse(ref, **options)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn(str(self.root), caught.exception.message)

    async def test_pdf_page_and_statuses(self):
        pdf(self.root / "data.PDF")
        result = await self.block("data.PDF", page=2)
        self.assertEqual(result["document_ref"], "data.PDF")
        self.assertEqual(result["format"], "pdf")
        self.assertEqual((result["page"], result["page_count"]), (2, 3))
        self.assertEqual(result["text"], "Revenue 123")
        self.assertEqual((await self.block("data.PDF"))["text"], "first")
        await self.error("OCR_REQUIRED", "data.PDF", page=3)
        await self.error("INVALID_ARGUMENT", "data.PDF", page=4)
        pdf(self.root / "locked.pdf", encrypt=True)
        await self.error("DOCUMENT_ENCRYPTED", "locked.pdf")

    async def test_docx_heading_scope_and_pagination(self):
        (self.root / "reports").mkdir()
        ref = "reports/年度.docx"
        docx(self.root / ref)
        text, cursor = "", None
        while True:
            page = await self.parse(ref, section="财务", max_chars=4, cursor=cursor)
            block = page["blocks"][0]
            self.assertEqual(block["section"], "财务")
            self.assertLessEqual(len(block["text"]), 4)
            self.assertEqual(page["truncated"], page["next_cursor"] is not None)
            text += block["text"]
            if not page["truncated"]:
                break
            self.assertNotEqual(cursor, page["next_cursor"])
            cursor = page["next_cursor"]
            self.assertLess(len(text), 100)
        self.assertEqual(text, "财务\n收入 123\n支出\n42")
        whole = await self.block(ref)
        self.assertIn("前言", whole["text"])
        self.assertIn("结论", whole["text"])
        await self.error("INVALID_ARGUMENT", ref, section="收入")

    async def test_docx_uses_one_text_box_and_preserves_repeated_paragraphs(self):
        ref = "drawing.docx"
        box = "<w:txbxContent><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:txbxContent>"
        for backup in ("收入 123", "旧值"):
            with self.subTest(backup=backup):
                compatibility_docx(self.root / ref, f"""
                    <w:p><w:r><mc:AlternateContent>
                        <mc:Choice Requires="shape">
                            <w:drawing><shape:wsp><shape:txbx>{box.format("收入 123")}
                            </shape:txbx></shape:wsp></w:drawing>
                        </mc:Choice>
                        <mc:Fallback>
                            <w:pict><v:shape><v:textbox>{box.format(backup)}
                            </v:textbox></v:shape></w:pict>
                        </mc:Fallback>
                    </mc:AlternateContent></w:r></w:p>
                    <w:p><w:r><w:t>明细</w:t></w:r></w:p>
                    <w:p><w:r><w:t>明细</w:t></w:r></w:p>""")
                text = (await self.block(ref, section="财务"))["text"]
                self.assertEqual(text, "财务\n收入 123\n明细\n明细")

    async def test_docx_text_box_headings_have_an_independent_outline(self):
        ref = "diagram.docx"
        compatibility_docx(self.root / ref, """
            <w:p><w:r><mc:AlternateContent>
                <mc:Choice Requires="shape">
                    <w:drawing><shape:wsp><shape:txbx><w:txbxContent>
                        <w:p><w:pPr><w:outlineLvl w:val="0"/></w:pPr><w:r><w:t>示意图</w:t></w:r></w:p>
                        <w:p><w:r><w:t>图片说明</w:t></w:r></w:p>
                    </w:txbxContent></shape:txbx></shape:wsp></w:drawing>
                </mc:Choice>
                <mc:Fallback><w:t>备用内容</w:t></mc:Fallback>
            </mc:AlternateContent></w:r></w:p>
            <w:p><w:r><w:t>本期收入 123</w:t></w:r></w:p>
            <w:p><w:pPr><w:outlineLvl w:val="0"/></w:pPr><w:r><w:t>附录</w:t></w:r></w:p>""")
        expected = "财务\n示意图\n图片说明\n本期收入 123"
        self.assertEqual((await self.block(ref))["text"], expected + "\n附录")
        self.assertEqual((await self.block(ref, section="示意图"))["text"], "示意图\n图片说明")
        first = await self.parse(ref, section="财务", max_chars=11)
        self.assertTrue(first["truncated"])
        second = await self.block(ref, section="财务", max_chars=11, cursor=first["next_cursor"])
        self.assertEqual(first["blocks"][0]["text"] + second["text"], expected)

    async def test_docx_box_section_stops_at_its_own_heading_and_ignores_nested_box_headings(self):
        ref = "nested-box.docx"
        compatibility_docx(self.root / ref, """
            <w:p><w:r><w:pict><v:shape><v:textbox><w:txbxContent>
                <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>图例</w:t></w:r></w:p>
                <w:p><w:r><w:drawing><shape:wsp><shape:txbx><w:txbxContent>
                    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>注释</w:t></w:r></w:p>
                    <w:p><w:r><w:t>说明</w:t></w:r></w:p>
                </w:txbxContent></shape:txbx></shape:wsp></w:drawing></w:r></w:p>
                <w:p><w:r><w:t>图例内容</w:t></w:r></w:p>
                <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>补充</w:t></w:r></w:p>
            </w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>
            <w:p><w:r><w:t>正文</w:t></w:r></w:p>""")
        self.assertEqual((await self.block(ref, section="图例"))["text"], "图例\n注释\n说明\n图例内容")
        self.assertEqual((await self.block(ref, section="注释"))["text"], "注释\n说明")
        self.assertEqual((await self.block(ref, section="补充"))["text"], "补充")

    async def test_docx_nonbreaking_hyphen_and_position_tab_do_not_merge_fields(self):
        ref = "contracts.docx"
        compatibility_docx(self.root / ref, """
            <w:p><w:r><w:t>合同 123</w:t><w:noBreakHyphen/><w:t>456</w:t></w:r>
            <w:r><w:ptab w:alignment="right" w:relativeTo="margin" w:leader="none"/>
            <w:t>78</w:t><w:tab/><w:t>90</w:t></w:r></w:p>""")
        self.assertEqual((await self.block(ref))["text"], "财务\n合同 123\u2011456\t78\t90")

    async def test_docx_chooses_by_in_scope_namespaces_and_ignores_unsupported_content(self):
        ref = "choices.docx"
        compatibility_docx(self.root / ref, """
            <mc:AlternateContent>
                <mc:Choice Requires="shape future">
                    <w:p><w:pPr><w:outlineLvl w:val="0"/></w:pPr><w:r><w:t>附录</w:t></w:r></w:p>
                </mc:Choice>
                <mc:Choice xmlns:shape="urn:test:unknown" Requires="shape">
                    <w:p><w:r><w:t>未知</w:t></w:r></w:p>
                </mc:Choice>
                <mc:Fallback><w:p><w:r><w:t>备用</w:t></w:r></w:p></mc:Fallback>
            </mc:AlternateContent>
            <mc:AlternateContent>
                <mc:Choice Requires="future"><w:p><w:r><w:t>忽略</w:t></w:r></w:p></mc:Choice>
            </mc:AlternateContent>
            <mc:AlternateContent>
                <mc:Choice Requires="shape w"><w:p><w:r><w:t>首选</w:t></w:r></w:p></mc:Choice>
                <mc:Choice Requires="w"><w:p><w:r><w:t>次选</w:t></w:r></w:p></mc:Choice>
            </mc:AlternateContent>""")
        self.assertEqual((await self.block(ref, section="财务"))["text"], "财务\n备用\n首选")

    async def test_docx_nested_inline_choices_respect_section_boundaries(self):
        ref = "nested.docx"
        compatibility_docx(self.root / ref, """
            <w:p><w:r><w:t>收入</w:t><mc:AlternateContent>
                <mc:Choice Requires="shape"><mc:AlternateContent>
                    <mc:Choice Requires="future"><w:t>旧值</w:t></mc:Choice>
                    <mc:Fallback><w:t>123</w:t></mc:Fallback>
                </mc:AlternateContent></mc:Choice>
                <mc:Fallback><w:t>456</w:t></mc:Fallback>
            </mc:AlternateContent><w:t>元</w:t></w:r></w:p>
            <w:p><mc:AlternateContent>
                <mc:Choice Requires="w"><w:pPr><w:outlineLvl w:val="0"/></w:pPr></mc:Choice>
                <mc:Fallback><w:pPr/></mc:Fallback>
            </mc:AlternateContent><w:r><w:t>附录</w:t></w:r></w:p>""")
        self.assertEqual((await self.block(ref, section="财务"))["text"], "财务\n收入123元")

    async def test_docx_inherited_headings_close_sections_and_include_children(self):
        ref = "financials.docx"
        styled_docx(self.root / ref, [
            ("Custom", "Base", None), ("Base", "Heading1", None), ("Heading1", None, 0),
            ("Sub", "Custom", 1), ("Body", "Custom", 9), ("BodyCopy", "Body", None),
        ], [
            ("财务", "Heading1", None), ("本期收入 123", None, None),
            ("子章节", "Sub", None), ("明细", "Custom", 9), ("结果", "BodyCopy", None),
            ("附录", "Custom", None), ("上期收入 456", None, None),
            ("结论", "Sub", 0), ("其他内容", None, None),
        ])
        for section, expected in (("财务", "财务\n本期收入 123\n子章节\n明细\n结果"),
                                  ("子章节", "子章节\n明细\n结果"),
                                  ("附录", "附录\n上期收入 456"), ("结论", "结论\n其他内容")):
            with self.subTest(section=section):
                self.assertEqual((await self.block(ref, section=section))["text"], expected)
        for name in ("明细", "结果"):
            await self.error("INVALID_ARGUMENT", ref, section=name)

    async def test_docx_missing_and_cyclic_styles_and_duplicate_headings(self):
        ref = "styles.docx"
        styled_docx(self.root / ref, [
            ("A", "B", None), ("B", "A", None), ("C", "Missing", None), ("D", "A", None),
            ("One", None, 0), ("Custom", "One", None),
        ], [
            ("开始", "One", None), ("正文甲", "A", None), ("正文乙", "D", None), ("正文丙", "C", None),
            ("附录", "Custom", None), ("附录", "One", None),
        ])
        self.assertEqual((await self.block(ref, section="开始"))["text"], "开始\n正文甲\n正文乙\n正文丙")
        await self.error("INVALID_ARGUMENT", ref, section="附录")

    async def test_docx_deep_chain_resolves_without_recursion(self):
        ref = "deep.docx"
        chain = [(f"s{i}", f"s{i + 1}", None) for i in range(1200)]
        styled_docx(self.root / ref, chain + [("s1200", None, 0)],
                     [("财务", "s0", None), ("123", None, None), ("附录", "s999", None)])
        self.assertEqual((await self.block(ref, section="财务"))["text"], "财务\n123")

    async def test_continuation_checks_source_selection_and_content(self):
        docx(self.root / "a.docx")
        docx(self.root / "b.docx")
        first = await self.parse("a.docx", max_chars=12)
        continuation = {"max_chars": 12, "cursor": first["next_cursor"]}
        with patch.object(documents, "_parse") as parse:
            await self.error("INVALID_CURSOR", "b.docx", **continuation)
            await self.error("INVALID_CURSOR", "a.docx", section="财务", **continuation)
            await self.error("INVALID_CURSOR", "a.docx", cursor=first["next_cursor"])
            await self.error("INVALID_CURSOR", "a.docx", cursor="forged")
            parse.assert_not_awaited()
        selected = await self.parse("a.docx", section="财务", max_chars=4)
        with ZipFile(self.root / "a.docx", "w") as archive:
            archive.writestr("word/document.xml", "<document><body><p><t>短文</t></p></body></document>")
        await self.error("CONTENT_CHANGED", "a.docx", **continuation)
        await self.error("CONTENT_CHANGED", "a.docx", section="财务", max_chars=4, cursor=selected["next_cursor"])

    async def test_nested_text_boxes_and_output_limits(self):
        with ZipFile(self.root / "box.docx", "w") as archive:
            archive.writestr("word/document.xml", "<document><body><p><t>outer</t><box><p><t>inner</t>"
                             "</p></box></p></body></document>")
        self.assertEqual((await self.block("box.docx"))["text"], "outer\ninner")
        with ZipFile(self.root / "large.docx", "w", ZIP_DEFLATED) as archive:
            xml = "<document><body>" + ("<p><t>" + "a" * 1_000_000 + "</t></p>") * 2 + "</body></document>"
            archive.writestr("word/document.xml", xml)
        await self.error("DOCUMENT_TOO_LARGE", "large.docx")

    async def test_xlsx_sheet_coordinates_and_cached_values_only(self):
        xlsx(self.root / "a.xlsx")
        result = await self.block("a.xlsx", sheet="财务")
        self.assertEqual(result["sheet"], "财务")
        self.assertEqual(result["text"], "3\t收入\t\t123\n5\tTRUE\t246\t[公式未缓存]")
        self.assertEqual((await self.block("a.xlsx"))["text"], "1\t目录")
        await self.error("INVALID_ARGUMENT", "a.xlsx", sheet="其他")
        xlsx(self.root / "external.xlsx", external=True)
        await self.error("DOCUMENT_DAMAGED", "external.xlsx", sheet="财务")

    async def test_xlsx_ignores_pronunciation_in_inline_and_shared_strings(self):
        xlsx(self.root / "phonetic.xlsx", phonetics=True)
        first = await self.block("phonetic.xlsx")
        second = await self.block("phonetic.xlsx", sheet="财务")
        self.assertEqual(first["text"], "1\t目录")
        self.assertEqual(second["text"], "3\t收入\t\t123\n5\tTRUE\t246\t[公式未缓存]")

    async def test_xlsx_first_chart_is_skipped_unless_explicitly_selected(self):
        xlsx(self.root / "chart.xlsx", first_chart=True)
        result = await self.block("chart.xlsx")
        self.assertEqual(result["sheet"], "财务")
        self.assertEqual(result, await self.block("chart.xlsx", sheet="财务"))
        await self.error("DOCUMENT_UNSUPPORTED", "chart.xlsx", sheet="首页")
        await self.error("INVALID_ARGUMENT", "chart.xlsx", sheet="不存在")
        xlsx(self.root / "external.xlsx", first_chart=True, external=True)
        await self.error("DOCUMENT_DAMAGED", "external.xlsx")

    async def test_xlsx_only_charts_is_unsupported(self):
        with ZipFile(self.root / "charts.xlsx", "w") as package:
            package.writestr("xl/workbook.xml", '<workbook xmlns:r="urn:rel"><sheets>'
                             '<sheet name="图表" r:id="one"/></sheets></workbook>')
            package.writestr("xl/_rels/workbook.xml.rels", '<Relationships><Relationship Id="one" '
                             'Type="urn:rel/chartsheet" Target="chartsheets/sheet1.xml"/></Relationships>')
            package.writestr("xl/chartsheets/sheet1.xml", "<chartsheet/>")
        await self.error("DOCUMENT_UNSUPPORTED", "charts.xlsx")

    async def test_xlsx_duplicate_sheet_relationship_is_ambiguous(self):
        with ZipFile(self.root / "ambiguous.xlsx", "w") as package:
            package.writestr("xl/workbook.xml", '<workbook xmlns:r="urn:rel"><sheets>'
                             '<sheet name="财务" r:id="one"/></sheets></workbook>')
            package.writestr("xl/_rels/workbook.xml.rels", '<Relationships>'
                             '<Relationship Id="one" Type="urn:rel/chartsheet" Target="chartsheets/sheet1.xml"/>'
                             '<Relationship Id="one" Type="urn:rel/worksheet" Target="worksheets/sheet1.xml"/>'
                             '</Relationships>')
            package.writestr("xl/worksheets/sheet1.xml", "<worksheet><sheetData/></worksheet>")
        await self.error("DOCUMENT_DAMAGED", "ambiguous.xlsx")

    async def test_unconfigured_or_untrusted_paths_never_start_work(self):
        docx(self.root / "ok.docx")
        (self.root / "linked.docx").symlink_to(self.root / "ok.docx")
        (self.root / "linked").symlink_to(self.root)
        os.mkfifo(self.root / "pipe.pdf")
        with patch.object(documents, "_parse") as parse:
            for ref in ("../file.pdf", "dir/../file.pdf", "file:///data.pdf", "/file.pdf", "dir//file.pdf",
                        "linked.docx", "linked/ok.docx", "pipe.pdf", "C:\\private.pdf", "private\0.pdf"):
                await self.error("DOCUMENT_DENIED", ref)
            await self.error("DOCUMENT_NOT_FOUND", "missing.pdf")
            await self.error("DOCUMENT_UNSUPPORTED", "file.txt")
            for root in ("", "/", ".", str(self.root / "linked"), str(self.root / "missing")):
                with patch.dict(os.environ, MCP_DOCUMENT_ROOT=root):
                    self.assertFalse(local.configured("documents.parse"))
                    await self.error("TOOL_UNAVAILABLE", "ok.docx")
            parse.assert_not_awaited()

    async def test_document_root_is_opened_once_without_repeating_preflight(self):
        docx(self.root / "ok.docx")
        with patch.object(documents, "configured", side_effect=AssertionError("repeated preflight")), \
                patch.object(documents, "_root", wraps=documents._root) as root:
            self.assertIn("收入", (await self.block("ok.docx"))["text"])
            root.assert_called_once_with()
        with patch.dict(os.environ, MCP_DOCUMENT_ROOT=str(self.root / "ok.docx")):
            await self.error("TOOL_UNAVAILABLE", "ok.docx")

    async def test_selectors_and_bounds_checked_before_work(self):
        with patch.object(documents, "_parse") as parse:
            for args in ({"page": 0}, {"page": True}, {"page": 2001}, {"sheet": "第一"},
                         {"section": "正文"}, {"offset": -1}, {"max_chars": 20001}):
                await self.error("INVALID_ARGUMENT", "file.pdf", **args)
            with open(self.root / "large.docx", "wb") as file:
                file.truncate(documents.MAX_BYTES + 1)
            await self.error("DOCUMENT_TOO_LARGE", "large.docx")
            parse.assert_not_awaited()

    async def test_damaged_encrypted_or_excessive_office_data(self):
        path = self.root / "a.docx"
        path.write_bytes(b"bad zip data")
        await self.error("DOCUMENT_DAMAGED", path.name)
        path.write_bytes(bytes.fromhex("D0CF11E0A1B11AE1"))
        await self.error("DOCUMENT_ENCRYPTED", path.name)
        with ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", '<!DOCTYPE document><document><body/></document>')
        await self.error("DOCUMENT_DAMAGED", path.name)
        with ZipFile(path, "w", ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", b" " * (8 * 1024 * 1024 + 1))
        await self.error("DOCUMENT_TOO_LARGE", path.name)

    async def test_worker_deadline_reaps_process_and_releases_slot(self):
        docx(self.root / "ok.docx")
        with patch.object(documents, "_TIMEOUT", 0):
            await self.error("TIMEOUT", "ok.docx")
        self.assertIn("财务", (await self.block("ok.docx"))["text"])

    async def test_cancellation_reaps_worker(self):
        docx(self.root / "ok.docx")
        loop = asyncio.get_running_loop()
        started = loop.create_future()
        create = asyncio.create_subprocess_exec

        async def observe(*args, **kwargs):
            child = await create(*args, **kwargs)
            started.set_result(child)
            return child

        with patch.object(asyncio, "create_subprocess_exec", observe):
            task = asyncio.create_task(documents.parse_document("ok.docx"))
            child = await asyncio.wait_for(started, timeout=3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertIsNotNone(child.returncode)
