"""
skills/_crawler.py — переиспользуемый краулер для SEO-скилов.

Особенности:
  • requests с реалистичными заголовками
  • опциональный fallback на Playwright для SPA-сайтов
  • адаптивный Accept-Encoding в зависимости от наличия brotli
  • извлечение внутренних ссылок и их обход в ширину
  • дедуп URL (исключая фрагменты #anchor)
  • защита от краулинга чужих доменов
"""

import time
from typing import Iterator, Tuple, Set, Optional, Callable, List
from urllib.parse import urljoin, urlparse

# Используем общую инфраструктуру agency_core, чтобы не дублировать
# заголовки и Playwright-обёртку. Если agency_core почему-то нельзя
# импортировать (например, изолированный запуск скила), то fallback'имся.
try:
    from agency_core import (
        REALISTIC_HEADERS, _smart_get, _fetch_via_playwright,
        PLAYWRIGHT_AVAILABLE, REQUESTS_AVAILABLE, _BROTLI_AVAILABLE,
    )
except ImportError:
    REALISTIC_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate",
    }
    PLAYWRIGHT_AVAILABLE = False
    REQUESTS_AVAILABLE = False
    _BROTLI_AVAILABLE = False
    _smart_get = None
    _fetch_via_playwright = None

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None


def _is_internal(url: str, base_domain: str) -> bool:
    """Проверяет что URL принадлежит тому же домену."""
    try:
        host = urlparse(url).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        base = base_domain.lower()
        if base.startswith("www."):
            base = base[4:]
        return host == base or host.endswith("." + base)
    except Exception:
        return False


def _normalize_url(url: str) -> str:
    """Убирает якоря (#anchor) и trailing slash для нормализации."""
    parsed = urlparse(url)
    cleaned = parsed._replace(fragment="").geturl()
    return cleaned.rstrip("/")


def crawl_pages(
    start_url: str,
    max_pages: int,
    on_log: Optional[Callable[[str], None]] = None,
    timeout: int = 15,
    pause_between_requests: float = 0.3,
) -> Iterator[Tuple[str, str, int]]:
    """
    Обходит сайт начиная со start_url. Yield-ит пары (url, html, status_code)
    для каждой успешно загруженной страницы. Останавливается на max_pages.

    Параметры:
      start_url  — точка входа
      max_pages  — максимальное число страниц для обхода
      on_log     — callback для прогресса
      timeout    — таймаут одного запроса (сек)
      pause_between_requests — пауза между запросами (вежливость)

    Используется обход в ширину (BFS): сначала собираем все ссылки с главной,
    потом идём по ним по одной. Если ссылок мало (SPA-сайт) — пробуем Playwright.
    """
    if not REQUESTS_AVAILABLE or _smart_get is None:
        if on_log:
            on_log("[ERROR] Библиотека requests недоступна — краулер не работает.")
        return

    if BeautifulSoup is None:
        if on_log:
            on_log("[ERROR] beautifulsoup4 не установлен — краулер не работает.")
        return

    base_domain = urlparse(start_url).netloc
    visited: Set[str] = set()
    queue: List[str] = [_normalize_url(start_url)]
    spa_detected = False

    while queue and len(visited) < max_pages:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)

        if on_log:
            on_log(f"[{len(visited)}/{max_pages}] Загрузка: {current}")

        # Если SPA-режим уже включён (предыдущая страница оказалась SPA),
        # сразу идём через Playwright, минуя requests. Это драматически
        # ускоряет работу и даёт правильный HTML с lazy-loaded картинками.
        if spa_detected and PLAYWRIGHT_AVAILABLE and _fetch_via_playwright is not None:
            try:
                pw = _fetch_via_playwright(current)
            except Exception as e:
                if on_log:
                    on_log(f"  [ERROR Playwright] {e}")
                continue
            if pw.get("error"):
                if on_log:
                    on_log(f"  [SKIP] Playwright: {pw.get('error')}")
                continue
            html = pw.get("html") or ""
            status = pw.get("status", 200)
            method = "playwright"
        else:
            # Получаем страницу через _smart_get (умеет fallback на Playwright)
            try:
                fetch = _smart_get(current, timeout=timeout)
            except Exception as e:
                if on_log:
                    on_log(f"  [ERROR] {e}")
                continue

            if fetch.get("error") or fetch.get("status", 0) == 0:
                if on_log:
                    on_log(f"  [SKIP] не загрузилось ({fetch.get('error', 'unknown')})")
                continue

            status = fetch["status"]
            html = fetch.get("text") or ""
            method = fetch.get("method", "requests")

            # SPA-эвристика: если на первой странице requests вернул 200
            # но мало <a> и есть SPA-маркеры — переходим на Playwright.
            # ИЛИ если картинок мало при наличии lazy-load атрибутов (data-src) —
            # значит сайт ленивой загрузкой подгружает картинки, что для аудита
            # alt-тегов критично.
            if (PLAYWRIGHT_AVAILABLE
                    and method == "requests"
                    and status == 200
                    and _fetch_via_playwright is not None):
                html_lower = html.lower()
                link_count = html_lower.count("<a ")
                spa_markers = (
                    'id="root"' in html_lower
                    or 'id="__next"' in html_lower
                    or 'id="app"' in html_lower
                    or '__next_data__' in html_lower
                )
                # Маркеры lazy-load: на example.com картинки чаще через data-src
                # подгружаются, а не через прямой src.
                lazy_markers = (
                    'data-src=' in html_lower
                    or 'data-original=' in html_lower
                    or 'loading="lazy"' in html_lower
                )
                if (link_count < 10 and spa_markers) or (spa_markers and lazy_markers):
                    if on_log:
                        on_log(f"  [SPA] переключаюсь на Playwright (sticky-режим)")
                    pw = _fetch_via_playwright(current)
                    if not pw.get("error") and pw.get("html"):
                        html = pw["html"]
                        spa_detected = True
                        method = "playwright"

        yield current, html, status

        # Парсим ссылки — пополняем очередь
        try:
            soup = BeautifulSoup(html, "lxml") if html else None
        except Exception:
            soup = None
        if soup is None:
            time.sleep(pause_between_requests)
            continue

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith("#") or href.startswith("javascript:"):
                continue
            absolute = urljoin(current, href)
            absolute = _normalize_url(absolute)
            if not _is_internal(absolute, base_domain):
                continue
            if absolute in visited or absolute in queue:
                continue
            queue.append(absolute)

        time.sleep(pause_between_requests)

    if on_log:
        on_log(f"Краулер закончил: посещено {len(visited)} страниц.")
