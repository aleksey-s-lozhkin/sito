"""Извлечение и очистка текста документов."""

import logging
import plistlib
import re
from html.parser import HTMLParser

import pdfplumber
from docx import Document as DocxDocument
from openpyxl import load_workbook

logger = logging.getLogger(__name__)


def clean_extracted_text(text):
    """Очищает извлечённый текст для улучшения поиска"""
    if not text:
        return ""

    # Заменяем NUL символы на пробелы
    text = text.replace("\x00", " ")

    # Убираем лишние пробелы (более одного подряд)
    text = re.sub(r"[ \t]{2,}", " ", text)

    # Нормализуем переносы строк (3+ переносов → 2)
    text = re.sub(r"\n{3,}", "\n\n", text)

    # Убираем пробелы в начале/конце строк
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines)

    return text.strip()


def _rewind(source):
    """Возвращает указатель в начало, если source — файловый объект.

    Тот же объект дальше сохраняется Django как файл документа, поэтому оставлять
    его прочитанным нельзя: записался бы пустой файл.
    """
    seek = getattr(source, "seek", None)
    if callable(seek):
        try:
            seek(0)
        except (OSError, ValueError):
            logger.warning("Не удалось вернуть указатель файла в начало", exc_info=True)


def _read_text(source):
    """Читает txt из пути или из файлового объекта."""
    if hasattr(source, "read"):
        data = source.read()
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return data
    with open(source, encoding="utf-8", errors="replace") as f:
        return f.read()


def _extract_pdf_text(source):
    """Текст из PDF через pdfplumber.

    Раньше здесь был pypdf, и он портил текст: у него нет геометрии страницы,
    поэтому слова склеивались («первогопослеперечисленныесимволы») и рвались
    («з овые ф ункции»). pdfplumber собирает слова из глифов по расстоянию между
    ними, и на десяти документах корпуса мусорных слов стало 11,0 % против
    13,1 %, а найденных python-слов 325 против 299.
    """
    if hasattr(source, "seek"):
        source.seek(0)

    parts = []
    with pdfplumber.open(source) as pdf:
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
    return "\n".join(parts)


class _HtmlTextExtractor(HTMLParser):
    """Собирает видимый текст страницы, выбрасывая скрипты и стили.

    Сторонняя библиотека ради одного формата не нужна: HTMLParser есть в
    стандартной библиотеке. Блочные теги превращаются в переводы строк, чтобы
    абзацы не склеивались в одну строку.
    """

    #: Содержимое этих тегов в текст не попадает: это код и служебная разметка.
    _SKIP = {"script", "style", "noscript", "template", "svg", "head"}
    #: Эти теги разделяют блоки текста.
    _BLOCK = {
        "p",
        "div",
        "br",
        "li",
        "ul",
        "ol",
        "tr",
        "td",
        "th",
        "table",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "section",
        "article",
        "header",
        "footer",
        "nav",
        "pre",
        "blockquote",
        "hr",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in self._BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self._parts.append(data)

    def text(self):
        return "".join(self._parts)


def _extract_webarchive_text(source):
    """Текст сохранённой в Safari страницы (.webarchive).

    Формат — plist (бинарный или XML), внутри ключ ``WebMainResource``:
    ``WebResourceData`` — байты HTML страницы, ``WebResourceTextEncodingName`` —
    её кодировка. Иногда главный ресурс пуст, а сама страница лежит в
    ``WebSubresources`` — тогда берём первый ресурс с типом text/html.
    """
    if hasattr(source, "seek"):
        source.seek(0)
    if hasattr(source, "read"):
        raw = source.read()
    else:
        with open(source, "rb") as handle:
            raw = handle.read()
    if isinstance(raw, str):
        raw = raw.encode("utf-8")

    archive = plistlib.loads(raw)
    resource = archive.get("WebMainResource") or {}
    payload = resource.get("WebResourceData") or b""

    if not payload:
        for item in archive.get("WebSubresources") or []:
            if (item.get("WebResourceMIMEType") or "").startswith("text/html"):
                resource = item
                payload = item.get("WebResourceData") or b""
                break

    if isinstance(payload, str):
        html = payload
    else:
        charset = resource.get("WebResourceTextEncodingName") or "utf-8"
        try:
            html = payload.decode(charset, errors="replace")
        except LookupError:
            html = payload.decode("utf-8", errors="replace")

    parser = _HtmlTextExtractor()
    parser.feed(html)
    parser.close()
    return parser.text()


def extract_text_from_file(source, file_type):
    """Извлекает текст из файла: PDF, DOCX, XLSX, TXT, MD, PY, WEBARCHIVE.

    ``source`` — путь к файлу или файловый объект. Работа с объектом позволяет
    извлечь текст из загруженного файла до его сохранения: раньше документ
    сохранялся дважды — сначала пустой, потом с текстом, прочитанным обратно с
    диска по пути MEDIA_ROOT.

    Для ``md`` и ``py`` текст берётся как есть (исходники шпаргалок): они дают
    идеальный текст, и извлечение из PDF для них не нужно.
    """
    text = ""

    try:
        if file_type == "pdf":
            text = _extract_pdf_text(source)

        elif file_type == "docx":
            doc = DocxDocument(source)
            for para in doc.paragraphs:
                text += para.text + "\n"
            for table in doc.tables:
                for row in table.rows:
                    for cell in row.cells:
                        text += cell.text + " "
                    text += "\n"

        elif file_type == "xlsx":
            wb = load_workbook(source, data_only=True)
            for sheet in wb.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    text += " ".join([str(cell) for cell in row if cell]) + "\n"

        elif file_type in ("txt", "md", "py"):
            # Исходники шпаргалок: если файл есть в текстовом виде, он даёт
            # идеальный текст, и вся возня с PDF не нужна.
            text = _read_text(source)

        elif file_type == "webarchive":
            # Сохранённая страница Safari: HTML внутри plist.
            text = _extract_webarchive_text(source)

        else:
            logger.warning("Извлечение текста для типа %s не поддерживается", file_type)
            return ""

    except Exception as e:
        logger.error(f"Error extracting text from {source}: {e}", exc_info=True)
        return ""

    finally:
        _rewind(source)

    return clean_extracted_text(text)
