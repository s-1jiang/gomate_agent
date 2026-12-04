from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import ZipFile

import pytest

from app.core.errors import AppError
from app.retrieval.docx import MAX_FILE_BYTES, parse_docx


def test_body_order_tables_hyperlinks_and_visible_revisions(docx_file):
    body = """
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>出行笔记</w:t></w:r></w:p>
    <w:p><w:r><w:t>预约</w:t><w:tab/><w:t>说明</w:t><w:br/></w:r>
      <w:hyperlink><w:r><w:t>查看原文</w:t></w:r></w:hyperlink>
      <w:del><w:r><w:delText>DELETED_CANARY</w:delText></w:r></w:del>
      <w:r><w:instrText>FIELD_CODE_CANARY</w:instrText></w:r>
      <w:ins><w:r><w:t>新增文字</w:t></w:r></w:ins></w:p>
    <w:tbl><w:tr><w:tc><w:p><w:r><w:t>地点</w:t></w:r></w:p></w:tc>
    <w:tc><w:p><w:r><w:t>时间</w:t></w:r></w:p></w:tc></w:tr>
    <w:tr><w:tc><w:p><w:r><w:t>博物馆</w:t></w:r></w:p></w:tc>
    <w:tc><w:p><w:r><w:t>09:00</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
    <w:p><w:r><w:t>结束</w:t></w:r></w:p>
    """
    preview = parse_docx(docx_file(body), "游玩.DOCX")
    assert preview.title == preview.source_ref == "游玩.DOCX"
    assert (
        preview.content == "出行笔记\n预约\t说明\n查看原文新增文字\n地点\t时间\n博物馆\t09:00\n结束"
    )


def test_content_controls_and_nested_table_text(docx_file):
    body = """<w:sdt><w:sdtContent><w:p><w:r><w:t>标题</w:t></w:r></w:p></w:sdtContent></w:sdt>
    <w:tbl><w:tr><w:tc><w:p><w:r><w:t>外层</w:t></w:r></w:p>
    <w:tbl><w:tr><w:tc><w:p><w:r><w:t>内层</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
    </w:tc><w:tc><w:p><w:r><w:t>右列</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"""
    assert parse_docx(docx_file(body), "nested.docx").content == "标题\n外层\n内层\t右列"


def test_utf16_and_strict_wordprocessingml(docx_file):
    namespace = "http://purl.oclc.org/ooxml/wordprocessingml/main"
    xml = (
        f'<?xml version="1.0" encoding="utf-16"?><w:document xmlns:w="{namespace}">'
        "<w:body><w:p><w:r><w:t>中文正文</w:t></w:r></w:p></w:body></w:document>"
    ).encode("utf-16")
    assert parse_docx(docx_file(xml=xml), "strict.docx").content == "中文正文"


@pytest.mark.parametrize(
    "name,code",
    [
        ("notes.doc", "DOCUMENT_FORMAT"),
        ("notes.pdf", "DOCUMENT_FORMAT"),
        ("../notes.docx", "DOCUMENT_FILENAME"),
        ("C:\\notes.docx", "DOCUMENT_FILENAME"),
        ("\x00notes.docx", "DOCUMENT_FILENAME"),
        (".docx", "DOCUMENT_FORMAT"),
    ],
)
def test_rejects_unsupported_names(docx_file, name, code):
    with pytest.raises(AppError) as error:
        parse_docx(docx_file(), name)
    assert error.value.code == code


@pytest.mark.parametrize("data", [b"plain text", b"PK\x03\x04broken", b""])
def test_rejects_corrupt_and_renamed_files(data):
    with pytest.raises(AppError) as error:
        parse_docx(data, "fake.docx")
    assert error.value.code == "DOCUMENT_INVALID"


def test_rejects_old_or_password_protected_office_data():
    with pytest.raises(AppError) as error:
        parse_docx(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"encrypted", "secret.docx")
    assert error.value.code == "DOCUMENT_ENCRYPTED"


def test_corrupt_deflate_stream_is_a_document_error(docx_file):
    data = bytearray(docx_file())
    with ZipFile(BytesIO(data)) as archive:
        info = archive.getinfo("word/document.xml")
    offset = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    data[offset] = 7  # Reserved DEFLATE block type: malformed data with an intact ZIP directory.
    with pytest.raises(AppError) as error:
        parse_docx(bytes(data), "corrupt.docx")
    assert error.value.code == "DOCUMENT_INVALID"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_rejects_dtd_and_external_entities(docx_file, encoding):
    xml = (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        '<!DOCTYPE document [<!ENTITY secret SYSTEM "file:///PRIVATE_CANARY">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>&secret;</w:t></w:r></w:p></w:body></w:document>"
    ).encode(encoding)
    with pytest.raises(AppError) as error:
        parse_docx(docx_file(xml=xml), "entity.docx")
    assert error.value.code == "DOCUMENT_INVALID"
    assert "PRIVATE_CANARY" not in error.value.message


def test_rejects_macro_enabled_or_non_word_package(docx_file):
    types = (
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Override PartName="/word/document.xml" '
        b'ContentType="application/vnd.ms-word.document.macroEnabled.main+xml"/></Types>'
    )
    with pytest.raises(AppError) as error:
        parse_docx(docx_file(extra={"[Content_Types].xml": types}), "macro.docx")
    assert error.value.code == "DOCUMENT_INVALID"


def test_rejects_zip_expansion_and_deep_xml(docx_file):
    with pytest.raises(AppError) as error:
        parse_docx(docx_file(extra={"huge.bin": b"0" * 20_000_001}), "bomb.docx")
    assert error.value.code == "DOCUMENT_COMPLEXITY"
    with pytest.raises(AppError) as error:
        parse_docx(docx_file("<w:sdt>" * 65 + "</w:sdt>" * 65), "deep.docx")
    assert error.value.code == "DOCUMENT_COMPLEXITY"


def test_file_and_text_limits_and_image_only_document(docx_file):
    for data, code in [
        (b"0" * (MAX_FILE_BYTES + 1), "DOCUMENT_TOO_LARGE"),
        (docx_file("<w:p><w:r><w:drawing/></w:r></w:p>"), "DOCUMENT_EMPTY"),
        (
            docx_file("<w:p><w:r><w:t>" + "字" * 100_001 + "</w:t></w:r></w:p>"),
            "DOCUMENT_TEXT_TOO_LARGE",
        ),
    ]:
        with pytest.raises(AppError) as error:
            parse_docx(data, "limit.docx")
        assert error.value.code == code
    text = "字" * 100_000
    assert (
        parse_docx(docx_file(f"<w:p><w:r><w:t>{escape(text)}</w:t></w:r></w:p>"), "ok.docx").content
        == text
    )
