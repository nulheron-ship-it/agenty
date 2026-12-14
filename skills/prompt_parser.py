"""
skills/prompt_parser.py — парсер естественно-языковых промптов в вызовы скилов.

Идея: пользователь пишет обычную фразу вроде
    "проверь битые ссылки на example.com до 500 страниц"
а парсер БЕЗ LLM (регулярки + ключевые слова) понимает:
    skill_code = "broken_links"
    params = {"start_url": "https://example.com", "max_pages": 500}

═══════════════════════════════════════════════════════════════════
ЧЕМУ НАУЧИЛИСЬ (дефекты первой версии, найденные на реальных промптах)
═══════════════════════════════════════════════════════════════════

1. ПЕРЕХВАТ КОМПЛЕКСНЫХ ЗАДАЧ — самый опасный дефект.
   Промпт "проанализируй example.com как SEO, проверь ранжирование в Яндексе,
   ошибки в мета тегах, проблемы вёрстки и UX, дай отчёт в docx со
   скриншотами" содержит "мета тег" + "дубликат" + URL — и парсер запускал
   ОДИН скил meta_duplicates вместо полного аудита агентами. Пользователь
   молча получал Excel вместо запрошенного docx со скриншотами.
   ЛЕЧЕНИЕ: маркеры "только для агентов" (_AGENT_ONLY_MARKERS). Если промпт
   требует того, чего скилы не умеют (скриншоты, docx, UX-оценка, проверка
   ранжирования, написание кода) — задача сразу уходит агентам, даже если
   ключевые слова скила совпали.

2. ЛОЖНЫЕ СРАБАТЫВАНИЯ ПО ПОДСТРОКЕ.
   "предложи альтернативные способы продвижения example.com" → срабатывал
   alt_audit, потому что "альт" — подстрока слова "альтернативные".
   ЛЕЧЕНИЕ: сопоставление по границам слов. Ключевое слово без "*" требует
   границу справа; со "*" — допускает суффикс (для русских основ:
   "ссылк*" → ссылки/ссылок/ссылками).

3. ПОТЕРЯ ВТОРОГО СКИЛА.
   "проверь и битые ссылки и alt теги на example.com" → запускался только
   broken_links, alt_audit молча терялся.
   ЛЕЧЕНИЕ: parse_prompt_multi() возвращает ЦЕПОЧКУ скилов; они выполняются
   последовательно, отчёты уходят одним письмом.

4. ЗАШИТЫЙ СПИСОК СКИЛОВ.
   Когда в v1.7.25 добавятся html_validation / js_errors / page_speed, парсер
   молча их проигнорирует — ровно та же ошибка, что была с зашитым списком
   бесплатных моделей OpenRouter (устарел за 3 месяца).
   ЛЕЧЕНИЕ: coverage_report() сверяет реестр скилов со словарём ключевых слов.
   app.py логирует предупреждение при старте — забыть триггеры незаметно
   больше нельзя.

5. КИРИЛЛИЧЕСКИЕ ДОМЕНЫ.
   "пример.рф" не распознавался как URL. ЛЕЧЕНИЕ: кириллица в regex домена.

ПРИНЦИП: парсер намеренно консервативен. Лучше отдать задачу агентам, чем
ошибочно подменить сложную задачу одним скилом.
"""

import re
from typing import Optional, Tuple, Dict, Any, List


# ---------------------------------------------------------------------------
# МАРКЕРЫ "ТОЛЬКО ДЛЯ АГЕНТОВ"
# ---------------------------------------------------------------------------
# Скилы умеют: обойти сайт, распарсить HTML, посчитать, выгрузить в Excel.
# Скилы НЕ умеют: скриншоты, docx с картинками, оценка UX, проверка позиций
# в поисковиках, написание кода, рассуждения и суммаризация.
# Если промпт просит что-то из второго списка — задача для агентов.
_AGENT_ONLY_MARKERS = [
    # Формат вывода, которого скилы не дают
    "docx", "в формате doc", "ворд", "word-файл", "презентац", "pdf",
    # Скриншоты и визуал
    "скриншот", "screenshot", "снимок экрана", "визуальн",
    # Субъективная оценка
    "ux", "ui", "юзабилити", "usability", "удобство", "как пользователь",
    "глазами пользователя", "дизайн", "впечатлен", "вёрстк", "верстк",
    # Поисковая выдача и позиции — скилы не ходят в поисковики
    "ранжир", "позици", "выдач", "сниппет", "snippet", "серп", "serp",
    "вебмастер",
    # Просьба написать код или инструмент
    "напиши скрипт", "напиши код", "напиши программ", "разработай скрипт",
    "напиши парсер", "напиши инструмент",
    # Аналитика и рассуждения
    "суммариз", "вывод", "рекомендаци", "приоритет", "почему это нужно",
    "на что влияет", "на что она влияет", "объясни",
]

# ---------------------------------------------------------------------------
# КЛЮЧЕВЫЕ СЛОВА СКИЛОВ
# ---------------------------------------------------------------------------
# Соглашение по записи:
#   "alt"          — точное совпадение, суффикс НЕ допускается
#                    (сработает на "alt", "alt-тег"; не сработает на "altered")
#   "ссылк*"       — основа, любой суффикс допускается (ссылки/ссылок/ссылками)
#   "битые ссылк*" — многословный шаблон; между словами допускаются пробелы
#                    и дефисы
_SKILL_KEYWORDS = {
    "alt_audit": [
        "alt", "альт", "alt-тег*", "alt-тэг*", "alt-атрибут*", "альт-тег*",
        "alt тег*", "альт тег*", "alt атрибут*", "alt-текст*", "alt текст*",
        "картинк* без alt", "изображени* без alt", "без alt",
    ],
    "meta_duplicates": [
        "дубликат* meta", "дубликат* мета", "дубл* meta", "дубл* мета",
        "повторяющ* title", "повторяющ* description", "одинаков* title",
        "одинаков* description", "одинаков* мета", "уникальност* title",
        "мета-тег*", "мета тег*", "meta тег*", "meta-тег*",
        "title", "description", "дескрипшн", "дубликат* тайтл*",
    ],
    "headings_audit": [
        "h1", "h2", "h3", "заголовк*", "структур* заголовк*",
        "иерархи* заголовк*", "теги h", "heading*",
    ],
    "broken_links": [
        "битые ссылк*", "битых ссылок", "битая ссылк*", "broken link*",
        "мертвые ссылк*", "мёртвые ссылк*", "нерабочие ссылк*", "404",
        "4xx", "5xx", "неработающ* ссылк*", "сломанн* ссылк*",
        "проверь ссылк*", "проверк* ссылок",
    ],
    "sitemap_validate": [
        "sitemap", "sitemap.xml", "карт* сайта", "сайтмап",
        "валидаци* sitemap",
    ],
}

# "Сильные" ключевые слова — при конфликте побеждают. Например "sitemap"
# однозначно указывает на sitemap_validate, даже если рядом есть "title".
_STRONG_KEYWORDS = {
    "sitemap_validate": ["sitemap", "карт* сайта", "сайтмап"],
    "broken_links": ["битые ссылк*", "битых ссылок", "404", "broken link*",
                     "мертвые ссылк*", "мёртвые ссылк*"],
    "alt_audit": ["alt", "альт", "alt-тег*", "alt-атрибут*", "alt тег*"],
}

# Человекочитаемые названия для сообщений в UI/лог
_SKILL_NAMES = {
    "alt_audit": "Аудит alt-атрибутов",
    "meta_duplicates": "Дубликаты meta-тегов",
    "headings_audit": "Аудит заголовков",
    "broken_links": "Битые ссылки",
    "sitemap_validate": "Валидация sitemap.xml",
}


# ---------------------------------------------------------------------------
# Сопоставление по границам слов
# ---------------------------------------------------------------------------

_kw_cache: Dict[str, Any] = {}


def _kw_pattern(keyword: str):
    """
    Строит регулярку для ключевого слова с учётом соглашения о "*".

      "alt"          → (?<!\\w)alt(?!\\w)         — точно, без суффикса
      "ссылк*"       → (?<!\\w)ссылк              — основа, суффикс любой
      "битые ссылк*" → (?<!\\w)битые[\\s\\-]+ссылк
    """
    if keyword in _kw_cache:
        return _kw_cache[keyword]

    words = keyword.split(" ")
    parts = []
    for w in words:
        open_suffix = w.endswith("*")
        w_body = w[:-1] if open_suffix else w
        esc = re.escape(w_body)
        # Если у слова стоит "*", допускаем окончание СРАЗУ после основы —
        # это нужно для многословных шаблонов: "карт* сайта" должно совпасть
        # с "карту сайта", "карты сайта", "карте сайта".
        # Для последнего слова шаблона \w* избыточен (там работает tail),
        # но безвреден и упрощает логику.
        parts.append(esc + r"\w*" if open_suffix else esc)
    joined = r"[\s\-]+".join(parts)

    # Если последнее слово шаблона помечено "*" — суффикс разрешён,
    # иначе запрещаем продолжение слова (защита от "альтернативные").
    last_open = words[-1].endswith("*")
    tail = "" if last_open else r"(?!\w)"

    pattern = re.compile(r"(?<!\w)" + joined + tail, re.IGNORECASE | re.UNICODE)
    _kw_cache[keyword] = pattern
    return pattern


def _kw_hits(text: str, keywords: List[str]) -> int:
    """Сколько ключевых слов из списка встретилось (по границам слов)."""
    return sum(1 for kw in keywords if _kw_pattern(kw).search(text))


def has_agent_only_markers(text: str) -> List[str]:
    """
    Возвращает список найденных маркеров "только для агентов".
    Пустой список = скилы подходят.
    """
    found = []
    for marker in _AGENT_ONLY_MARKERS:
        # Маркеры записаны основами ("ранжир", "позици") — допускаем суффикс.
        if re.search(r"(?<!\w)" + re.escape(marker), text,
                     re.IGNORECASE | re.UNICODE):
            found.append(marker)
    return found


# ---------------------------------------------------------------------------
# Извлечение URL и числа страниц
# ---------------------------------------------------------------------------

_TLDS = (
    "ru|com|net|org|io|su|me|tv|info|biz|online|store|site|app|dev|pro|"
    "ua|by|kz|de|fr|uk|us|cn|jp|xyz|рф|су|орг|укр"
)

_DOMAIN_RE = re.compile(
    r"(?<![\w@.])(?:www\.)?"
    r"(?:[a-z0-9\u0430-\u044f\u0451](?:[a-z0-9\u0430-\u044f\u0451\-]{0,61}[a-z0-9\u0430-\u044f\u0451])?\.)+"
    r"(?:" + _TLDS + r")"
    r"(?:/[^\s,\)\]\"']*)?",
    re.IGNORECASE | re.UNICODE,
)


def _extract_url(text: str) -> Optional[str]:
    """
    Достаёт URL из текста. Понимает полные ссылки и голые домены,
    включая кириллические (пример.рф). Возвращает URL со схемой или None.
    """
    m = re.search(r"https?://[^\s,\)\]\"']+", text, re.IGNORECASE)
    if m:
        return m.group(0).rstrip(".,;:!?")

    m = _DOMAIN_RE.search(text)
    if m:
        return "https://" + m.group(0).rstrip(".,;:!?")
    return None


def _extract_max_pages(text: str, default: int = 100) -> int:
    """Достаёт число страниц из "до 500 страниц", "100 страничек", "2000 стр"."""
    patterns = [
        r"(\d+)\s*(?:страниц\w*|страничек|стр\.?|page[s]?)",
        r"(?:до|на|по|максимум|макс\.?|не более)\s*(\d+)\s*(?:страниц\w*|стр|page)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE | re.UNICODE)
        if m:
            try:
                val = int(m.group(1))
                if val > 0:
                    return val
            except (ValueError, IndexError):
                continue
    return default


def _build_params(skill_code: str, text: str, url: str) -> Dict[str, Any]:
    """Собирает параметры под конкретный скил."""
    if skill_code == "sitemap_validate":
        u = url
        if "sitemap" not in u.lower() and not u.lower().endswith(".xml"):
            u = u.rstrip("/") + "/sitemap.xml"
        return {"sitemap_url": u}

    params: Dict[str, Any] = {
        "start_url": url,
        "max_pages": _extract_max_pages(text, default=100),
    }

    if skill_code == "broken_links":
        # broken_links медленнее (HEAD-запрос на каждую ссылку), лимит 500
        if params["max_pages"] > 500:
            params["max_pages"] = 500
        low = text.lower()
        if re.search(r"(?<!\w)(внешн|external)", low, re.UNICODE):
            params["check_external"] = True
        elif re.search(r"(?<!\w)(только внутр|внутренн)", low, re.UNICODE):
            params["check_external"] = False

    return params


# ---------------------------------------------------------------------------
# Главные функции
# ---------------------------------------------------------------------------

def parse_prompt_multi(text: str) -> List[Tuple[str, Dict[str, Any]]]:
    """
    Распознаёт ВСЕ скилы, упомянутые в промпте, и возвращает цепочку
    [(skill_code, params), ...] для последовательного выполнения.

    Пустой список означает "пусть задачу выполняют агенты" и возвращается если:
      • промпт пустой
      • есть маркеры "только для агентов" (скриншоты, docx, UX, ранжирование…)
      • не найден URL
      • ни один скил не распознан
    """
    if not text or not text.strip():
        return []

    # ── Шаг 1: маркеры "только для агентов" — самая важная проверка.
    # Если промпт требует того, чего скилы не умеют, НЕ перехватываем задачу.
    if has_agent_only_markers(text):
        return []

    # ── Шаг 2: какие скилы упомянуты
    matched: List[str] = []
    for skill_code, keywords in _SKILL_KEYWORDS.items():
        if _kw_hits(text, keywords) > 0:
            matched.append(skill_code)

    if not matched:
        return []

    # ── Шаг 3: URL обязателен — без него скил не запустить
    url = _extract_url(text)
    if not url:
        return []

    # ── Шаг 4: разрешение конфликтов.
    # Если часть скилов совпала по "слабым" словам (например "title" в промпте
    # про битые ссылки), оставляем только те, у которых сильное совпадение.
    strong = [c for c in matched
              if c in _STRONG_KEYWORDS and _kw_hits(text, _STRONG_KEYWORDS[c]) > 0]

    chosen = strong if (strong and len(matched) > len(strong)) else matched

    # Порядок выполнения: быстрые проверки раньше медленных
    order = ["sitemap_validate", "meta_duplicates", "headings_audit",
             "alt_audit", "broken_links"]
    chosen = sorted(chosen, key=lambda c: order.index(c) if c in order else 99)

    return [(code, _build_params(code, text, url)) for code in chosen]


def parse_prompt(text: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """
    Обратно-совместимая обёртка: первый распознанный скил или None.
    Новый код должен использовать parse_prompt_multi().
    """
    chain = parse_prompt_multi(text)
    return chain[0] if chain else None


def explain_parse(text: str) -> str:
    """
    Человекочитаемое объяснение результата — для UI и лога.
    Всегда объясняет ПОЧЕМУ задача ушла агентам, если ушла.
    """
    if not text or not text.strip():
        return "Пустая задача."

    markers = has_agent_only_markers(text)
    if markers:
        shown = ", ".join(markers[:4])
        more = " и др." if len(markers) > 4 else ""
        return (f"Задачу выполнят агенты: промпт требует возможностей вне скилов "
                f"({shown}{more}).")

    chain = parse_prompt_multi(text)
    if not chain:
        if not _extract_url(text):
            return "Задачу выполнят агенты: в промпте не найден адрес сайта."
        return "Задачу выполнят агенты: не распознан конкретный скил."

    if len(chain) == 1:
        code, params = chain[0]
        name = _SKILL_NAMES.get(code, code)
        if code == "sitemap_validate":
            return f"Распознан скил «{name}», sitemap: {params['sitemap_url']}"
        return (f"Распознан скил «{name}», сайт {params['start_url']}, "
                f"до {params['max_pages']} страниц")

    names = " → ".join(_SKILL_NAMES.get(c, c) for c, _ in chain)
    first_params = chain[0][1]
    site = first_params.get("start_url") or first_params.get("sitemap_url", "")
    return f"Распознана цепочка из {len(chain)} скилов: {names} (сайт {site})"


def coverage_report() -> Dict[str, Any]:
    """
    Сверяет реестр скилов со словарём ключевых слов парсера.

    Зачем: когда в проект добавляется новый скил, легко забыть прописать для
    него триггеры — и парсер будет молча его игнорировать. Ровно эта ошибка
    была допущена с зашитым списком бесплатных моделей OpenRouter.
    app.py вызывает эту функцию при старте и пишет предупреждение в лог.

    Returns:
        {"covered": [...], "uncovered": [...], "orphan": [...]}
        uncovered — скилы из реестра без ключевых слов (нужно добавить)
        orphan    — ключевые слова для скилов, которых нет в реестре
    """
    try:
        from skills import list_skills
        registry = {s["code"] for s in list_skills()}
    except Exception:
        return {"covered": [], "uncovered": [], "orphan": []}

    parser_codes = set(_SKILL_KEYWORDS.keys())
    return {
        "covered": sorted(registry & parser_codes),
        "uncovered": sorted(registry - parser_codes),
        "orphan": sorted(parser_codes - registry),
    }
