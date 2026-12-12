"""OCR документов, из которых не извлекается текст.

Сканы (книга, снятая в TIFF, фотографии страниц, шпаргалка со шрифтами в
кривых) дают от `pdfplumber` пустоту: документ выглядит загруженным, лежит в
списке и **никогда не находится поиском**. Такие документы уже видно — по
`MIN_EXTRACTED_CHARS` их ловит `describe_unreadable_documents`, но описание
не заменяет текст.

Здесь текст дочитывается по-настоящему: каждая страница рендерится в картинку
и распознаётся `tesseract`'ом. Языки — `rus+eng`: без английского модель
читает «Python» как «Руоп» и «Ру(Воп», а таких слов в книгах про код много.

Запуск:

    python manage.py ocr_documents                 # только посмотреть, что нашлось
    python manage.py ocr_documents --dry-run       # то же, явно
    python manage.py ocr_documents --document 55   # один документ
    python manage.py ocr_documents --limit 2       # первые два

Почему отдельная команда, а не извлечение в запросе: 256 страниц — это ~13
минут работы процессора, столько HTTP-запрос держать нельзя. Почему вручную,
а не в фоновом потоке: tesseract и рендер — это CPU и память того же хоста,
где живут чужие контейнеры, и запускать это стоит осознанно.

**После прогона обязателен `manage.py embed_chunks`**: сохранение документа
переписывает куски без `dense_vector`, и без эмбеддингов гибридный поиск тихо
отвечает полнотекстом.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pdfplumber
from django.core.management.base import BaseCommand, CommandError

from documents.constants import MIN_EXTRACTED_CHARS
from documents.models import Document
from documents.utils import clean_extracted_text

logger = logging.getLogger(__name__)

#: Разрешение отрисовки. 300 dpi — нижняя граница, на которой tesseract
#: уверенно читает книжный шрифт; на 200 dpi в замере терялись знаки.
DEFAULT_DPI = 300

#: Языки распознавания. Порядок важен: `rus` первой, иначе латиница в русских
#: словах начинает подменять целые слова.
DEFAULT_LANG = "rus+eng"

#: Страница, где распознано меньше этого, считается пустой (титул, разворот с
#: картинкой) и в текст не попадает.
MIN_PAGE_CHARS = 20


class Command(BaseCommand):
    help = "Распознать текст в документах без текстового слоя (сканы) через tesseract"

    def add_arguments(self, parser):
        parser.add_argument("--document", type=int, default=None, help="только этот документ по id")
        parser.add_argument("--limit", type=int, default=0, help="сколько документов обработать (0 — все)")
        parser.add_argument(
            "--dpi", type=int, default=DEFAULT_DPI, help=f"разрешение отрисовки (по умолчанию {DEFAULT_DPI})"
        )
        parser.add_argument("--lang", default=DEFAULT_LANG, help=f"языки tesseract (по умолчанию {DEFAULT_LANG})")
        parser.add_argument("--dry-run", action="store_true", help="только показать, что будет обработано")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        tesseract = None if dry_run else shutil.which("tesseract")
        if not dry_run and not tesseract:
            raise CommandError(
                "tesseract не найден. В образе это пакеты tesseract-ocr и tesseract-ocr-rus "
                "(Dockerfile); локально — `brew install tesseract tesseract-lang`."
            )

        targets = self._targets(options["document"], options["limit"])
        if not targets:
            self.stdout.write("Документов без текста нет.")
            return

        self.stdout.write(f"Документов без текста: {len(targets)}\n")
        for document in targets:
            self.stdout.write(f"  #{document.id} {document.file_name} — текста {len(document.text or '')} знаков")
            if dry_run:
                continue

            started = time.monotonic()
            text = self._recognize(document, options["dpi"], options["lang"], tesseract)
            elapsed = time.monotonic() - started

            if len(text) < MIN_EXTRACTED_CHARS:
                self.stdout.write(f"    распознано {len(text)} знаков за {elapsed:.0f} с — мало, не записываю")
                continue

            document.text = text
            document.save(update_fields=["text"])
            self.stdout.write(f"    записано {len(text)} знаков за {elapsed:.0f} с\n")

        if dry_run:
            self.stdout.write("\nЭто был показ. Повторить без --dry-run, чтобы распознать.")
        else:
            self.stdout.write("\nНе забудьте: manage.py embed_chunks (сохранение стирает вектора кусков).")

    def _targets(self, document_id, limit):
        """Документы с файлом, у которых текста меньше порога.

        Идём по всем: документов десятки, а условие «текста мало» зависит от
        содержимого, а не от поля в базе.
        """
        documents = Document.objects.exclude(file="").filter(file_type="pdf").order_by("id")
        if document_id:
            documents = documents.filter(pk=document_id)

        targets = [document for document in documents if len((document.text or "").strip()) < MIN_EXTRACTED_CHARS]
        return targets[:limit] if limit else targets

    def _recognize(self, document, dpi, lang, tesseract):
        """Текст всех страниц документа. Пустые страницы пропускаются."""
        parts = []
        with tempfile.TemporaryDirectory(prefix="ocr-") as workdir:
            with document.file.open("rb") as source, pdfplumber.open(source) as pdf:
                total = len(pdf.pages)
                self.stdout.write(f"    страниц: {total}, {dpi} dpi, языки {lang}")
                for number, page in enumerate(pdf.pages, start=1):
                    image_path = os.path.join(workdir, f"page-{number}.png")
                    page.to_image(resolution=dpi).save(image_path, format="PNG")
                    page_text = self._ocr_page(tesseract, image_path, lang, workdir, number)
                    if len(page_text.strip()) >= MIN_PAGE_CHARS:
                        parts.append(page_text)
                    if number % 20 == 0:
                        self.stdout.write(f"    {number}/{total}")
        return clean_extracted_text("\n\n".join(parts))

    def _ocr_page(self, tesseract, image_path, lang, workdir, number):
        """Текст одной страницы. Тихо возвращает пусто, если tesseract отказал.

        Одна нечитаемая страница не должна отменять всю книгу: остальные сто
        двадцать страниц всё равно полезны.
        """
        base = os.path.join(workdir, f"text-{number}")
        result = subprocess.run(
            [tesseract, image_path, base, "-l", lang],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            logger.warning("Страница %s: tesseract завершился с ошибкой: %s", number, result.stderr.strip())
            return ""

        output = Path(base + ".txt")
        if not output.exists():
            return ""
        return output.read_text(encoding="utf-8", errors="replace")
