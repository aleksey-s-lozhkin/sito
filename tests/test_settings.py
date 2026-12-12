"""Настройки, которые обязаны читаться из окружения.

CORS_ALLOWED_ORIGINS в продакшене молча подменялся захардкоженным списком
доменов, и переменная из .env не действовала: кросс-доменный клиент получал
отказ, причину которого не видно ни в логах, ни в настройках.
"""

import importlib
import os
import re
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase, override_settings

from config import settings as settings_module
from documents.constants import HIGHLIGHT_MAX_ANALYZED_OFFSET, MAX_FILE_SIZE


class CorsSettingsTest(SimpleTestCase):
    def test_allowed_origins_come_from_environment(self):
        with mock.patch.dict(
            os.environ,
            {"CORS_ALLOWED_ORIGINS": "https://consumer.example, https://second.example"},
        ):
            importlib.reload(settings_module)
            try:
                self.assertEqual(
                    settings_module.CORS_ALLOWED_ORIGINS,
                    ["https://consumer.example", "https://second.example"],
                )
            finally:
                # Возвращаем модуль в исходное состояние, чтобы не влиять на
                # остальные тесты.
                importlib.reload(settings_module)

    def test_production_exempts_health_from_https_redirect(self):
        """Проверка самой настройки: в проде редирект включён, health — в исключениях"""
        with mock.patch.dict(os.environ, {"DJANGO_DEBUG": "False"}):
            importlib.reload(settings_module)
            try:
                self.assertTrue(settings_module.SECURE_SSL_REDIRECT)
                self.assertEqual(settings_module.SECURE_REDIRECT_EXEMPT, [r"^health/"])
            finally:
                importlib.reload(settings_module)

    def test_empty_entries_are_dropped(self):
        with mock.patch.dict(os.environ, {"CORS_ALLOWED_ORIGINS": "https://one.example,,"}):
            importlib.reload(settings_module)
            try:
                self.assertEqual(settings_module.CORS_ALLOWED_ORIGINS, ["https://one.example"])
            finally:
                importlib.reload(settings_module)


class OllamaAndEmailSettingsTest(SimpleTestCase):
    """Переменные, которые были в примерах окружения, но игнорировались кодом.

    ``OLLAMA_VISION_MODEL`` и ``EMAIL_BACKEND`` присутствовали в
    ``.env.example``, а настройки их не читали: зрительная модель всегда
    оставалась ``gemma3:4b``, бэкенд почты — SMTP.
    """

    def test_vision_model_comes_from_environment(self):
        with mock.patch.dict(os.environ, {"OLLAMA_VISION_MODEL": "gemma3:12b"}):
            importlib.reload(settings_module)
            try:
                self.assertEqual(settings_module.OLLAMA_VISION_MODEL, "gemma3:12b")
            finally:
                importlib.reload(settings_module)

    def test_email_backend_comes_from_environment(self):
        with mock.patch.dict(
            os.environ,
            {"EMAIL_BACKEND": "django.core.mail.backends.console.EmailBackend"},
        ):
            importlib.reload(settings_module)
            try:
                self.assertEqual(
                    settings_module.EMAIL_BACKEND,
                    "django.core.mail.backends.console.EmailBackend",
                )
            finally:
                importlib.reload(settings_module)


class HealthHttpsRedirectTest(TestCase):
    """Проверки состояния должны отвечать по http изнутри контейнера.

    Docker healthcheck опрашивает http://127.0.0.1:8000/health/ready/, а в
    продакшене включён SECURE_SSL_REDIRECT: без исключения запрос уходил на
    https, urllib получал таймаут рукопожатия, контейнер оставался unhealthy и
    гейт деплоя не пропускал ни один релиз.
    """

    def test_health_endpoints_are_exempt_from_https_redirect(self):
        with override_settings(
            SECURE_SSL_REDIRECT=True,
            SECURE_REDIRECT_EXEMPT=[r"^health/"],
            ALLOWED_HOSTS=["testserver"],
        ):
            client = Client()
            self.assertEqual(client.get("/health/").status_code, 200)
            self.assertEqual(client.get("/health/ready/").status_code, 200)

    def test_other_pages_still_redirect_to_https(self):
        with override_settings(
            SECURE_SSL_REDIRECT=True,
            SECURE_REDIRECT_EXEMPT=[r"^health/"],
            ALLOWED_HOSTS=["testserver"],
        ):
            client = Client()
            self.assertEqual(client.get("/login/").status_code, 301)


class UploadLimitTest(SimpleTestCase):
    """Лимит файла в приложении и в vhost обязаны совпадать.

    Разъехавшись, они дают `413` от nginx вместо понятной ошибки приложения —
    ровно этот отказ уже случался (docs/DEPLOY.md), и заметить его можно было
    только по логам nginx: в логах Django запроса нет вовсе.
    """

    def test_nginx_body_limit_matches_application_limit(self):
        conf_path = Path(settings.BASE_DIR) / "deploy/nginx/sito.pyconstrictor.ru.conf"
        conf = conf_path.read_text(encoding="utf-8")
        match = re.search(r"client_max_body_size\s+(\d+)m;", conf)

        self.assertIsNotNone(match, "в vhost пропал client_max_body_size")
        self.assertEqual(int(match.group(1)) * 1024 * 1024, MAX_FILE_SIZE)


class HighlightLimitTest(SimpleTestCase):
    """Потолок подсветки обязан покрывать самые длинные тексты корпуса.

    11 декабря 2026 поиск отказал целиком после заливки крупных книг: текст в
    1,1–2,0 млн символов превышал стандартный потолок подсветки в 1 000 000, и
    Elasticsearch отвечал 400 на весь запрос — не на один документ. Веб-поиск
    показывал «Поиск временно недоступен», хотя кластер был зелёным.
    """

    def test_index_settings_allow_highlighting_long_text(self):
        from documents.documents import index

        limit = index._settings.get("highlight", {}).get("max_analyzed_offset")

        self.assertEqual(limit, HIGHLIGHT_MAX_ANALYZED_OFFSET)
        # Самая длинная книга корпуса — «Python. К вершинам мастерства»,
        # 2 030 994 символа. Потолок обязан быть выше с запасом.
        self.assertGreater(limit, 2_030_994)
