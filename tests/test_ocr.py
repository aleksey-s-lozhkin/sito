"""Проверки команды ocr_documents: выбор документов и сборка текста."""

import io
import os
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import TestCase

from documents.management.commands import ocr_documents
from documents.models import Document

User = get_user_model()


def make_pdf_upload(size=0):
    """Документ с PDF-файлом. Настоящий PDF не нужен: рендер и OCR подменены."""
    return ContentFile(b"%PDF-1.4\n" + b" " * size, name="scan.pdf")


class OcrTargetsTest(TestCase):
    """В работу идут только документы, у которых текста меньше порога."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="ocr@example.com", password="pass12345", is_active=True, is_email_verified=True
        )

    def _document(self, name, text, file_type="pdf"):
        document = Document.objects.create(
            user=self.user, file_name=name, file_type=file_type, text=text, text_source="file"
        )
        document.file.save(name, make_pdf_upload(), save=False)
        document.save()
        return document

    def test_documents_with_text_are_skipped(self):
        full = self._document("book.pdf", "Полный текст " * 100)
        self._document("scan.pdf", "")

        targets = ocr_documents.Command()._targets(None, None)

        self.assertNotIn(full.id, [document.id for document in targets])
        self.assertEqual(len(targets), 1)

    def test_document_argument_limits_scope(self):
        first = self._document("a.pdf", "")
        self._document("b.pdf", "")

        targets = ocr_documents.Command()._targets(first.id, None)

        self.assertEqual([document.id for document in targets], [first.id])

    def test_limit_cuts_list(self):
        self._document("a.pdf", "")
        self._document("b.pdf", "")

        self.assertEqual(len(ocr_documents.Command()._targets(None, 1)), 1)

    def test_non_pdf_files_are_ignored(self):
        self._document("notes.txt", "", file_type="txt")

        self.assertEqual(ocr_documents.Command()._targets(None, None), [])

    def test_document_without_file_is_ignored(self):
        Document.objects.create(user=self.user, file_name="empty.pdf", file_type="pdf", text="")

        self.assertEqual(ocr_documents.Command()._targets(None, None), [])


class OcrCommandTest(TestCase):
    """Команда отказывается работать без tesseract и пишет распознанное в text."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="ocr2@example.com", password="pass12345", is_active=True, is_email_verified=True
        )
        self.document = Document.objects.create(
            user=self.user, file_name="scan.pdf", file_type="pdf", text="", text_source="file"
        )
        self.document.file.save("scan.pdf", make_pdf_upload(), save=False)
        self.document.save()

    def test_missing_tesseract_raises_command_error(self):
        with mock.patch("documents.management.commands.ocr_documents.shutil.which", return_value=None):
            with self.assertRaises(CommandError):
                call_command("ocr_documents", stdout=io.StringIO())

    def test_recognized_text_is_saved(self):
        recognized = "Распознанный текст страницы. " * 20

        with mock.patch(
            "documents.management.commands.ocr_documents.shutil.which", return_value="/usr/bin/tesseract"
        ), mock.patch.object(ocr_documents.Command, "_recognize", return_value=recognized), mock.patch(
            "documents.models.Document.save"
        ) as save_mock:
            call_command("ocr_documents", stdout=io.StringIO())

        save_mock.assert_called_once()
        self.assertEqual(save_mock.call_args.kwargs["update_fields"], ["text"])

    def test_dry_run_does_not_recognize(self):
        with mock.patch(
            "documents.management.commands.ocr_documents.shutil.which", return_value=None
        ), mock.patch.object(ocr_documents.Command, "_recognize") as recognize:
            call_command("ocr_documents", "--dry-run", stdout=io.StringIO())

        recognize.assert_not_called()
        self.assertEqual(Document.objects.get(pk=self.document.pk).text, "")


class OcrPageTest(TestCase):
    """Отказ tesseract на одной странице не отменяет всю книгу."""

    def test_failed_page_returns_empty_text(self):
        with tempfile.TemporaryDirectory() as workdir:
            result = mock.Mock(returncode=1, stderr="boom")

            with mock.patch("documents.management.commands.ocr_documents.subprocess.run", return_value=result):
                text = ocr_documents.Command()._ocr_page("/usr/bin/tesseract", "page.png", "rus+eng", workdir, 1)

        self.assertEqual(text, "")

    def test_successful_page_reads_txt_output(self):
        with tempfile.TemporaryDirectory() as workdir:
            result = mock.Mock(returncode=0, stderr="")

            def fake_run(args, **kwargs):
                with open(os.path.join(workdir, "text-7.txt"), "w", encoding="utf-8") as handle:
                    handle.write("Страница семь")
                return result

            with mock.patch("documents.management.commands.ocr_documents.subprocess.run", side_effect=fake_run):
                text = ocr_documents.Command()._ocr_page("/usr/bin/tesseract", "page.png", "rus+eng", workdir, 7)

        self.assertEqual(text, "Страница семь")
