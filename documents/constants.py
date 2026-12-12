"""Общие ограничения и проверки для документов.

Раньше одни и те же числа были продублированы в views_web.py, views_api.py и
serializers.py, а web-форма не проверяла тип файла вообще — API проверял. Здесь
единственное место, где описаны правила.
"""

MAX_TEXT_LENGTH = 100_000
MAX_RUBRICS = 10
MAX_RUBRIC_LENGTH = 100
#: Лимит загрузки. Поднят с 20 до 100 МиБ 11 декабря 2026: в корпусе появились
#: книги (до 76 МиБ), а извлечение текста идёт в запросе, поэтому вместе с этим
#: лимитом в vhost поднят и `proxy_read_timeout`. Значение обязано совпадать с
#: `client_max_body_size` в nginx — иначе файл среднего размера получает 413 от
#: nginx, а не понятную ошибку от приложения.
MAX_FILE_SIZE = 100 * 1024 * 1024

#: Сколько символов поля ``text`` Elasticsearch соглашается разбирать для
#: подсветки. По умолчанию 1 000 000, и текст длиннее роняет запрос целиком:
#: `400 … exceeds the [index.highlight.max_analyzed_offset] limit`, после чего
#: веб-поиск отвечает «временно недоступен», хотя Elasticsearch жив. 11 декабря
#: 2026 так упал поиск после заливки шести крупных книг (текст до 2,03 млн
#: символов). Потолок взят с запасом над самым длинным текстом, но не «сколько
#: угодно»: от него зависит, сколько текста подсветка перебирает на каждый
#: найденный документ. Значение попадает в настройки индекса `documents`
#: (documents/documents.py), поэтому переживает пересборку индекса.
HIGHLIGHT_MAX_ANALYZED_OFFSET = 5_000_000

#: Сколько знаков считаем признаком текстового слоя в файле. Скан даёт
#: колонтитул и пару строк: на нашем корпусе такой PDF дал 47 знаков на семь
#: страниц. Такой документ честнее показать как «текст не извлёкся».
MIN_EXTRACTED_CHARS = 200
#: ``webarchive`` — сохранённая в Safari страница: это plist с HTML внутри.
#: Добавлен 12 декабря 2026 ради статьи про сессии и JWT — такие файлы уже
#: лежали в архиве учебных материалов.
ALLOWED_FILE_TYPES = ("pdf", "docx", "xlsx", "txt", "md", "py", "webarchive")


class DocumentValidationError(ValueError):
    """Нарушение правил документа. Сообщение показывается пользователю."""


def normalize_rubrics(raw) -> list:
    """Приводит рубрики к списку строк.

    Принимает и список (JSON API), и строку через запятую (web-форма).
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        items = raw
    else:
        raise DocumentValidationError("Рубрики должны быть списком или строкой через запятую")

    rubrics = []
    for item in items:
        if not isinstance(item, str):
            raise DocumentValidationError("Рубрики должны быть строками")
        rubric = item.strip()
        if rubric:
            rubrics.append(rubric)

    if len(rubrics) > MAX_RUBRICS:
        raise DocumentValidationError(f"Не более {MAX_RUBRICS} рубрик")
    for rubric in rubrics:
        if len(rubric) > MAX_RUBRIC_LENGTH:
            raise DocumentValidationError(
                f"Рубрика '{rubric[:50]}…' слишком длинная: максимум {MAX_RUBRIC_LENGTH} символов"
            )
    return rubrics


def validate_uploaded_file(uploaded_file) -> str:
    """Проверяет загруженный файл и возвращает его тип.

    Проверка общая для web-формы и API: раньше форма принимала что угодно, а
    API ограничивался списком типов.
    """
    if not uploaded_file:
        raise DocumentValidationError("Файл не передан")

    name = uploaded_file.name or ""
    if "." not in name:
        raise DocumentValidationError(f"Не удалось определить тип файла. Разрешены: {', '.join(ALLOWED_FILE_TYPES)}")

    file_type = name.rsplit(".", 1)[-1].lower()
    if file_type not in ALLOWED_FILE_TYPES:
        raise DocumentValidationError(f"Неподдерживаемый тип файла. Разрешены: {', '.join(ALLOWED_FILE_TYPES)}")

    size = getattr(uploaded_file, "size", None)
    if size is not None and size > MAX_FILE_SIZE:
        raise DocumentValidationError(f"Файл больше {MAX_FILE_SIZE // (1024 * 1024)} МБ")

    return file_type


def parse_positive_int(value, default: int = 1) -> int:
    """Преобразует параметр запроса в положительное число.

    int() на пустой строке падал с ValueError и отдавал 500: `?page=` приходит
    от ботов и от пагинации с пустым значением.
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 1 else default
