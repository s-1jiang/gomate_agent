"""Extract Word body text without opening external links or unpacking files to disk."""

from io import BytesIO
from xml.etree.ElementTree import ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse

from app.core.errors import AppError
from app.schemas.knowledge import DocumentPreview

MAX_FILE_BYTES = 5_000_000
MAX_TEXT_CHARS = 100_000
MAX_UNPACKED_BYTES = 20_000_000
MAX_XML_BYTES = 4_000_000
MAX_ENTRIES = 1_000
MAX_XML_NODES = 100_000
MAX_XML_DEPTH = 64
WORD_NAMESPACES = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}
CONTENT_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
DOCUMENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
SKIPPED = {
    "del",
    "moveFrom",
    "drawing",
    "pict",
    "object",
    "instrText",
    "delText",
    "sectPr",
    "tblPr",
    "trPr",
    "tcPr",
    "pPr",
    "rPr",
    "sdtPr",
}


def validate_filename(filename: str) -> None:
    if (
        not filename
        or len(filename) > 255
        or any(char in "/\\" or ord(char) < 32 for char in filename)
    ):
        raise AppError("DOCUMENT_FILENAME", "文件名无效，请重命名后上传", 400)
    if filename.lower().endswith(".doc"):
        raise AppError("DOCUMENT_FORMAT", "请先将旧版 Word 文件另存为 .docx 后导入", 415)
    if not filename.lower().endswith(".docx") or not filename[:-5].strip():
        raise AppError("DOCUMENT_FORMAT", "请选择 .docx 格式的 Word 文件", 415)


def too_complex():
    return AppError("DOCUMENT_COMPLEXITY", "文档内容过大或结构过于复杂，请拆分后导入", 413)


def parse_xml(data: bytes):
    # Bound the tree while parsing, including UTF-16 documents; reject all DTD/entity declarations.
    parser = iterparse(
        BytesIO(data),
        events=("start", "end"),
        forbid_dtd=True,
        forbid_entities=True,
        forbid_external=True,
    )
    nodes = depth = 0
    for event, _ in parser:
        if event == "start":
            nodes += 1
            depth += 1
            if nodes > MAX_XML_NODES or depth > MAX_XML_DEPTH:
                raise too_complex()
        else:
            depth -= 1
    return parser.root


def read_part(archive, name, limit=MAX_XML_BYTES):
    if archive.getinfo(name).file_size > limit:
        raise too_complex()
    with archive.open(name) as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise too_complex()
    return parse_xml(data)


def inline_text(node, namespace):
    kind = node.tag.removeprefix(namespace)
    if kind in SKIPPED:
        return
    if kind == "t":
        yield node.text or ""
    elif kind == "tab":
        yield "\t"
    elif kind in {"br", "cr"}:
        yield "\n"
    elif kind == "noBreakHyphen":
        yield "\u2011"
    else:
        for child in node:
            yield from inline_text(child, namespace)


def blocks(container, namespace):
    for node in container:
        kind = node.tag.removeprefix(namespace)
        if kind in SKIPPED:
            continue
        if kind == "p":
            yield "".join(inline_text(node, namespace))
        elif kind == "tbl":
            for row in node.findall(namespace + "tr"):
                cells = [
                    "\n".join(blocks(cell, namespace)).strip()
                    for cell in row.findall(namespace + "tc")
                ]
                yield "\t".join(cells)
        else:
            # Content controls and accepted insertions can wrap paragraphs/tables.
            yield from blocks(node, namespace)


def parse_docx(data: bytes, filename: str) -> DocumentPreview:
    validate_filename(filename)
    if len(data) > MAX_FILE_BYTES:
        raise AppError("DOCUMENT_TOO_LARGE", "Word 文件不能超过 5 MB", 413)
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise AppError("DOCUMENT_ENCRYPTED", "文件为旧版格式或已加密，请另存为未加密的 .docx", 400)
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > MAX_ENTRIES or sum(e.file_size for e in entries) > MAX_UNPACKED_BYTES:
                raise too_complex()
            if len(names) != len(set(names)):
                raise ValueError("Duplicate archive members")
            if any(e.flag_bits & 1 for e in entries):
                raise AppError("DOCUMENT_ENCRYPTED", "请移除 Word 文件密码后再导入", 400)
            if any(e.compress_type not in {ZIP_STORED, ZIP_DEFLATED} for e in entries):
                raise ValueError("Unsupported ZIP compression")
            types = read_part(archive, "[Content_Types].xml", 1_000_000)
            if types.tag != CONTENT_TYPES + "Types" or not any(
                item.get("PartName") == "/word/document.xml"
                and item.get("ContentType") == DOCUMENT_TYPE
                for item in types.findall(CONTENT_TYPES + "Override")
            ):
                raise ValueError("Not a Word document")
            document = read_part(archive, "word/document.xml")
    except (
        BadZipFile,
        KeyError,
        ValueError,
        EOFError,
        RuntimeError,
        NotImplementedError,
        OSError,
        ParseError,
        DefusedXmlException,
        ZlibError,
    ):
        raise AppError(
            "DOCUMENT_INVALID", "无法读取 Word 文件，请检查文件是否损坏并重新另存为 .docx", 400
        ) from None
    namespace = document.tag.removesuffix("document")
    if namespace not in {"{" + value + "}" for value in WORD_NAMESPACES}:
        raise AppError("DOCUMENT_INVALID", "文件不是有效的 Word 文档", 400)
    body = document.find(namespace + "body")
    if body is None:
        raise AppError("DOCUMENT_INVALID", "Word 文件缺少正文", 400)
    lines, characters = [], 0
    for line in blocks(body, namespace):
        if not line.strip():
            continue
        characters += len(line) + bool(lines)
        if characters > MAX_TEXT_CHARS:
            raise AppError(
                "DOCUMENT_TEXT_TOO_LARGE", "提取后的正文不能超过 100000 字符，请拆分后导入", 413
            )
        lines.append(line)
    content = "\n".join(lines).strip()
    if not content:
        raise AppError("DOCUMENT_EMPTY", "未提取到正文文字，请检查文件是否只有图片或扫描内容", 400)
    return DocumentPreview(title=filename[:200], source_ref=filename, content=content)
