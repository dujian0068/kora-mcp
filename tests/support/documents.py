"""Build local PDF, Word and Excel fixtures for tool and API tests."""

from zipfile import ZIP_DEFLATED, ZipFile

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def pdf(path, *, encrypt=False):
    writer = PdfWriter()
    for text in ("first", "Revenue 123", None):
        page = writer.add_blank_page(width=200, height=200)
        if text is None:
            continue
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 20 30 Td ({text}) Tj ET".encode())
        page.replace_contents(content)
    if encrypt:
        writer.encrypt("private")
    writer.write(str(path))


def docx(path):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    with ZipFile(path, "w", ZIP_DEFLATED) as package:
        package.writestr("word/styles.xml", f"""<w:styles xmlns:w="{ns}">
            <w:style w:styleId="one"><w:name w:val="heading 1"/></w:style>
        </w:styles>""")
        package.writestr("word/document.xml", f"""<w:document xmlns:w="{ns}"><w:body>
            <w:p><w:r><w:t>前言</w:t></w:r></w:p>
            <w:p><w:pPr><w:pStyle w:val="one"/></w:pPr><w:r><w:t>财务</w:t></w:r></w:p>
            <w:p><w:r><w:t>收入 </w:t></w:r><w:r><w:t>123</w:t></w:r></w:p>
            <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>支出</w:t></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>42</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
            <w:p><w:pPr><w:outlineLvl w:val="0"/></w:pPr><w:r><w:t>结论</w:t></w:r></w:p>
        </w:body></w:document>""")


def styled_docx(path, styles, paragraphs):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

    def outline(level):
        return "" if level is None else f'<w:outlineLvl w:val="{level}"/>'

    defs = []
    for key, parent, level in styles:
        base = f'<w:basedOn w:val="{parent}"/>' if parent else ""
        defs.append(f'<w:style w:type="paragraph" w:styleId="{key}">{base}'
                    f'<w:pPr>{outline(level)}</w:pPr></w:style>')
    body = []
    for label, style, level in paragraphs:
        ref = f'<w:pStyle w:val="{style}"/>' if style else ""
        body.append(f'<w:p><w:pPr>{ref}{outline(level)}</w:pPr><w:r><w:t>{label}</w:t></w:r></w:p>')
    with ZipFile(path, "w", ZIP_DEFLATED) as package:
        package.writestr("word/styles.xml", f'<w:styles xmlns:w="{ns}">{"".join(defs)}</w:styles>')
        package.writestr("word/document.xml",
                         f'<w:document xmlns:w="{ns}"><w:body>{"".join(body)}</w:body></w:document>')


def compatibility_docx(path, body):
    with ZipFile(path, "w", ZIP_DEFLATED) as package:
        package.writestr("word/document.xml", f"""<w:document
            xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
            xmlns:shape="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
            xmlns:v="urn:schemas-microsoft-com:vml" xmlns:future="urn:test:unknown">
            <w:body>
                <w:p><w:pPr><w:outlineLvl w:val="0"/></w:pPr><w:r><w:t>财务</w:t></w:r></w:p>
                {body}
            </w:body></w:document>""")


def xlsx(path, *, external=False, phonetics=False, first_chart=False):
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    mode = "External" if external else "Internal"
    first_type = "chartsheet" if first_chart else "worksheet"
    pronunciation = '<rPh sb="0" eb="2"><t>shouru</t></rPh>' if phonetics else ""
    inline_extra = ('<rPh sb="0" eb="2"><t>mulu</t></rPh>'
                    '<extLst><ext><t>metadata</t></ext></extLst>') if phonetics else ""
    with ZipFile(path, "w", ZIP_DEFLATED) as package:
        package.writestr("xl/workbook.xml", f"""<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>
            <sheet name="首页" sheetId="1" r:id="one"/><sheet name="财务" sheetId="2" r:id="two"/>
        </sheets></workbook>""")
        package.writestr("xl/_rels/workbook.xml.rels", f"""<Relationships>
            <Relationship Id="one" Type="{rel}/{first_type}" Target="{first_type}s/sheet1.xml"/>
            <Relationship Id="two" Type="{rel}/worksheet" Target="/xl/worksheets/finance.xml" TargetMode="{mode}"/>
        </Relationships>""")
        package.writestr("xl/sharedStrings.xml", f"""<sst xmlns="{ns}">
            <si><r><t>收</t></r><r><t>入</t></r>{pronunciation}</si>
        </sst>""")
        if first_chart:
            package.writestr("xl/chartsheets/sheet1.xml", f'<chartsheet xmlns="{ns}"/>')
        else:
            package.writestr("xl/worksheets/sheet1.xml", f"""<worksheet xmlns="{ns}"><sheetData>
                <row r="1"><c r="A1" t="inlineStr"><is><t>目录</t>{inline_extra}</is></c></row>
            </sheetData></worksheet>""")
        package.writestr("xl/worksheets/finance.xml", f"""<worksheet xmlns="{ns}"><sheetData>
            <row r="3"><c r="A3" t="s"><v>0</v></c><c r="C3"><v>123</v></c></row>
            <row r="5"><c r="A5" t="b"><v>1</v></c><c r="B5"><f>C3*2</f><v>246</v></c>
            <c r="C5"><f>C3*4</f></c></row>
        </sheetData></worksheet>""")
