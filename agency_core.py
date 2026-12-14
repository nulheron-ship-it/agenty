"""
Модуль для динамического создания и запуска агентов.
Используется веб-интерфейсом и может использоваться напрямую.

ОБНОВЛЁННАЯ ВЕРСИЯ с расширенными инструментами для работы в корпоративной среде.
"""
import sys
import os
os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
import subprocess
import json
import re
from datetime import datetime
from typing import List, Dict, Any, Tuple
from urllib.parse import urlparse, urljoin

sys.stdout.reconfigure(encoding='utf-8')

# ============================================================
# ВАЖНО: отключаем интерактивный ввод CrewAI до его импорта.
# Без этого после crew.kickoff() CrewAI печатает
#   "Would you like to view your execution traces? [y/N]"
# и блокирует тред на 20 секунд в ожидании input() от пустого stdin.
# Из-за этой 20-секундной паузы UI выглядит так, будто задача зависла.
# ============================================================
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")

# Страховка: если что-то всё же позовёт input() — сразу отвечаем "n".
# Без этого тред виснет когда stdin пустой (веб-сервер).
import builtins as _builtins
_real_input = _builtins.input
def _noninteractive_input(prompt=""):
    try:
        # Печатаем промпт в stdout, чтобы было видно в логах что кто-то спросил.
        print(prompt, "[auto-answered: n]")
    except Exception:
        pass
    return "n"
_builtins.input = _noninteractive_input

from crewai import Agent, Task, Crew, Process, LLM
from crewai.tools import tool
from crewai_tools import ScrapeWebsiteTool, FileReadTool, FileWriterTool

# Импорт системы обучения
from agency_learning import agency_memory, get_learning_context, save_run_result

# Импорт модуля безопасной конфигурации и локального подсчёта токенов
from config import load_api_key, get_selected_model, get_fallback_settings, get_selected_provider, save_selected_provider
import usage_tracker

# Импорт настроек LM Studio
try:
    from lm_studio_config import (
        get_lm_studio_settings,
        save_lm_studio_settings,
        get_available_models_from_lm_studio,
        is_lm_studio_available,
    )
except ImportError:
    def get_lm_studio_settings():
        return {"enabled": False, "url": "http://127.0.0.1:1234/v1", "model": ""}
    def save_lm_studio_settings(enabled, url="", model=""):
        pass
    def get_available_models_from_lm_studio(url):
        return []
    def is_lm_studio_available(url):
        return False, "lm_studio_config модуль не установлен"

# Импорт генератора .docx-отчётов (python-docx)
try:
    from report_generator import build_report_from_json, DOCX_AVAILABLE as REPORT_DOCX_OK
except Exception:
    REPORT_DOCX_OK = False

# Пути
# Рабочая папка: где агенты сохраняют файлы и запускают скрипты.
# По умолчанию — там же, где лежит этот файл (локальный вариант).
# Переопределяется через переменную окружения AGENCY_WORKDIR.
# Старый хардкод C:\Users\prylov\... убран — код теперь переносим.
PROJECT_DIR = os.environ.get("AGENCY_WORKDIR") or os.path.dirname(os.path.abspath(__file__))


def _safe_join(base_dir: str, filename: str) -> str:
    """
    Безопасная склейка путей: запрещает выход за пределы base_dir.
    Возвращает абсолютный путь внутри base_dir либо кидает ValueError.
    Нужен для защиты от path traversal (../../../Windows/System32/...).
    """
    base_abs = os.path.abspath(base_dir)
    # Отбрасываем абсолютные пути и разделители пути в filename
    clean_name = os.path.basename(filename) if os.path.isabs(filename) else filename
    full_abs = os.path.abspath(os.path.join(base_abs, clean_name))
    # Проверяем, что результат действительно внутри base_dir
    if not (full_abs == base_abs or full_abs.startswith(base_abs + os.sep)):
        raise ValueError(f"Путь '{filename}' выходит за пределы рабочей директории")
    return full_abs

# Проверка доступности опциональных библиотек
try:
    import mss
    MSS_AVAILABLE = True
except ImportError:
    MSS_AVAILABLE = False

try:
    import selenium
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.by import By
    SELENIUM_AVAILABLE = True
except ImportError:
    SELENIUM_AVAILABLE = False

try:
    import requests
    from bs4 import BeautifulSoup
    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False

# Проверка Playwright
try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

# Проверка openpyxl — для чтения/записи Excel
try:
    import openpyxl
    OPENPYXL_AVAILABLE = True
except ImportError:
    OPENPYXL_AVAILABLE = False


# ========================================================================
# Проверяем доступна ли библиотека brotli — если нет, не запрашиваем br
# в Accept-Encoding, иначе сервер вернёт сжатый контент который мы не разожмём.
try:
    import brotli  # noqa: F401
    _BROTLI_AVAILABLE = True
except ImportError:
    _BROTLI_AVAILABLE = False

# Реалистичные HTTP-заголовки как у настоящего Edge на Windows 11.
# Многие сайты (включая example.com) отдают 403 на минималистичный User-Agent —
# с расширенным набором заголовков проходит больше запросов.
# ========================================================================
REALISTIC_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 Edg/125.0.0.0"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    # Если brotli доступен — поддерживаем все три кодировки. Если нет — только
    # gzip и deflate, чтобы сервер не отдал нам Content-Encoding: br который
    # мы не сможем распаковать.
    "Accept-Encoding": ("gzip, deflate, br" if _BROTLI_AVAILABLE else "gzip, deflate"),
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
    "DNT": "1",
}


def _fetch_via_playwright(url: str, timeout_ms: int = 60000,
                          full_render: bool = True) -> dict:
    """
    Fallback для случаев, когда requests получает 403/429 от сайта.
    Открывает URL через реальный Edge и возвращает HTML + title + status.

    Если full_render=True (по умолчанию):
      - ждёт networkidle (DOM перестал меняться от XHR-запросов)
      - закрывает популярные popup-заглушки (cookie-bar, "скачайте приложение")
      - скроллит страницу до конца (включает lazy-load картинок)

    Это критично для SPA-сайтов вроде example.com: до scroll-а большинство
    карточек видео не показывают src у <img>, потому что lazy-loading
    отрабатывает только когда они попадают во viewport.

    Returns:
        {"html": str, "title": str, "status": int, "error": None}
        или {"error": "..."} если Playwright недоступен/упал
    """
    if not PLAYWRIGHT_AVAILABLE:
        return {"error": "Playwright недоступен для fallback"}

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                channel="msedge",
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            page = browser.new_page()
            page.set_viewport_size({"width": 1920, "height": 1080})
            response = page.goto(url, wait_until="load", timeout=timeout_ms)
            status = response.status if response else 0

            if full_render:
                # 1) Ждём пока сеть успокоится (XHR закончились, JS дорендерился).
                # SPA-сайты типа example.com подтягивают данные через 5-10 запросов
                # после первоначальной загрузки. Без networkidle получаем пустой каркас.
                try:
                    page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    # Бывает что networkidle не наступает (сайт постоянно
                    # стримит) — продолжаем с тем что есть.
                    pass
                page.wait_for_timeout(1000)

                # 2) Закрываем popup-заглушки. На example.com это окно "Wylsacom
                # теперь здесь", у других — cookie-баннер, "скачайте приложение".
                # Кликаем на кнопки закрытия — пробуем несколько селекторов.
                close_selectors = [
                    'button[aria-label*="закры" i]',
                    'button[aria-label*="close" i]',
                    'button[class*="close" i]',
                    'button[class*="dismiss" i]',
                    'button[class*="modal__close" i]',
                    '[role="dialog"] button[type="button"]',
                ]
                for sel in close_selectors:
                    try:
                        elements = page.locator(sel).all()
                        for el in elements[:3]:  # не больше 3 кликов на селектор
                            try:
                                if el.is_visible(timeout=500):
                                    el.click(timeout=1000)
                                    page.wait_for_timeout(300)
                            except Exception:
                                pass
                    except Exception:
                        pass

                # 3) Скроллим страницу до конца, медленно — это триггерит
                # lazy-load картинок и подгрузку нижних блоков. Без этого
                # alt_audit на ленточных сайтах (example.com, vk) видит только
                # первый экран и пропускает 90% картинок.
                try:
                    last_height = page.evaluate("document.body.scrollHeight")
                    for _ in range(8):  # макс 8 шагов скролла
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(800)
                        new_height = page.evaluate("document.body.scrollHeight")
                        if new_height == last_height:
                            break  # дальше не растёт — мы внизу
                        last_height = new_height
                    # Возврат наверх не делаем — нам нужен HTML после полного скролла.
                except Exception:
                    pass

            html = page.content()
            title = page.title()
            browser.close()
            return {"html": html, "title": title, "status": status, "error": None}
    except Exception as e:
        return {"error": f"Playwright fallback упал: {str(e)[:200]}"}


def _smart_get(url: str, timeout: int = 30, max_retries: int = 1) -> dict:
    """
    Умный HTTP-GET: сначала через requests с реалистичными заголовками.
    При получении 403/429/503 (признаки блокировки) автоматически переключается
    на Playwright (channel=msedge) — настоящий браузер проходит чаще.

    Это решает главную проблему: example.com и подобные отдают 403 на requests,
    но пускают на Edge. Агенты теперь не застревают на ровном месте.

    Returns:
        {
            "status": int,           # HTTP status code (0 если не удалось)
            "text": str,             # тело ответа (HTML)
            "headers": dict,         # заголовки ответа (только от requests)
            "final_url": str,        # URL после редиректов
            "method": "requests" | "playwright",   # как получили ответ
            "error": str | None,     # описание ошибки
        }
    """
    if not REQUESTS_AVAILABLE:
        return {"status": 0, "text": "", "headers": {}, "final_url": url,
                "method": "none", "error": "requests недоступен"}

    # Первая попытка — обычный requests с хорошими заголовками
    try:
        resp = requests.get(url, headers=REALISTIC_HEADERS, timeout=timeout, verify=True)
        # Если сайт отдал anti-bot статус — пробуем через Playwright
        if resp.status_code in (403, 429, 503) and PLAYWRIGHT_AVAILABLE:
            pw = _fetch_via_playwright(url)
            if not pw.get("error"):
                return {
                    "status": pw["status"],
                    "text": pw["html"],
                    "headers": {},
                    "final_url": url,
                    "method": "playwright",
                    "error": None,
                }
            # Playwright тоже не справился — возвращаем оригинальный ответ
        return {
            "status": resp.status_code,
            "text": resp.text,
            "headers": dict(resp.headers),
            "final_url": resp.url,
            "method": "requests",
            "error": None,
        }
    except requests.exceptions.RequestException as e:
        # Сеть упала — пробуем Playwright как последний шанс
        if PLAYWRIGHT_AVAILABLE:
            pw = _fetch_via_playwright(url)
            if not pw.get("error"):
                return {
                    "status": pw["status"],
                    "text": pw["html"],
                    "headers": {},
                    "final_url": url,
                    "method": "playwright",
                    "error": None,
                }
        return {"status": 0, "text": "", "headers": {}, "final_url": url,
                "method": "requests", "error": str(e)[:200]}


# ========================================================================
# Автоматический fallback моделей при 403 AllocationQuota.FreeTierOnly
#
# КАК ЭТО РАБОТАЕТ
# ----------------
# Когда Alibaba Cloud говорит «бесплатная квота модели X исчерпана», мы
# ловим это исключение и создаём новый LLM с следующей моделью из
# цепочки. CrewAI вызывает .call() как обычно — не знает, что модель
# поменялась. Контекст беседы не теряется: LiteLLM принимает messages
# как параметр каждого вызова, никакого стейта в самом LLM нет.
#
# ПАТТЕРНЫ ОШИБОК, КОТОРЫЕ СЧИТАЕМ «КВОТА ИСЧЕРПАНА»:
#   • AllocationQuota.FreeTierOnly (Alibaba возвращает при 403)
#   • rate limit / rate_limit (429)
#   • insufficient_quota (OpenAI-style)
# ОГРАНИЧЕНИЯ:
#   • Переключение происходит ТОЛЬКО между вызовами LLM — если ошибка
#     внутри цепочки retry LiteLLM, она пройдёт через max_retries=2
#     прежде чем дойти до нас.
#   • Полностью израсходованные модели пропускаются на следующих
#     вызовах (мы храним set исчерпанных в _exhausted).
# ========================================================================

# Паттерны, при которых считаем что текущая модель не работает и надо переключаться
_QUOTA_ERROR_MARKERS = [
    # Реально квота
    "allocationquota.freetieronly",
    "insufficient_quota",
    "quota exceeded",
    "rate limit",
    "rate_limit",
    "free tier",
    "free_tier",
    # Симптомы того что текущая модель плохо справляется с tool-calling
    # (часто turbo/flash). Лечится переключением на качественную модель.
    "internalerror.algo.invalidparameter",
    "function.arguments",
    "must be in json format",
    # Модель недоступна на ключе пользователя — например qwen-max не активирован
    # в Alibaba Cloud. Нужно идти к следующей модели в цепочке, иначе пользователь
    # получает фатальную ошибку и не может ничего сделать.
    "model_not_found",
    "does not exist or you do not have access",
]


def _is_quota_error(exc: Exception) -> bool:
    """Проверяет, является ли исключение сигналом 'квота кончилась'."""
    text = str(exc).lower()
    return any(marker in text for marker in _QUOTA_ERROR_MARKERS)


def _make_fallback_llm(chain: list, api_key: str, factory=None):
    """Создаёт настоящий crewai.LLM, но с подменённым методом .call(),
    который ловит ошибки квоты и пересоздаёт LLM на следующую модель из цепочки.

    Почему не класс-обёртка с __getattr__: pydantic в свежей crewai валидирует
    параметр llm у Agent строго (либо str, либо BaseLLM), и пускает только
    реальный LLM-объект. Обёртку (даже идеально проксирующую) он отвергает.
    Поэтому мы возвращаем настоящий LLM и патчим у него только call().

    Args:
        chain: список model_code в порядке попыток. Первый — стартовый.
        api_key: Dashscope API key.
        factory: ссылка на AgencyFactory (для синка factory.model_code и логов).

    Returns:
        Реальный экземпляр crewai.LLM с подменённым call().
    """
    def make_raw(model_code: str):
        return LLM(
            model=f"dashscope/{model_code}",
            api_key=api_key,
            timeout=120,
            max_retries=2,
        )

    # Вспомогательное состояние fallback-логики хранится в замыкании,
    # а не в полях LLM-объекта (чтобы pydantic не ругался на неизвестные поля).
    state = {
        "current_idx": 0,
        "exhausted": set(),
        "chain": list(chain),
    }
    # Создаём первый реальный LLM
    llm = make_raw(state["chain"][0])
    original_call = llm.call

    def try_switch_next() -> bool:
        """Переключает internals LLM на следующую модель цепочки.
        Возвращает True если удалось.
        """
        state["exhausted"].add(state["chain"][state["current_idx"]])
        for i in range(state["current_idx"] + 1, len(state["chain"])):
            candidate = state["chain"][i]
            if candidate in state["exhausted"]:
                continue
            old = state["chain"][state["current_idx"]]
            state["current_idx"] = i

            # Создаём новый LLM и копируем его internals в старый объект,
            # чтобы все ссылки на llm в Agent-ах остались валидны.
            # Конкретно: подменяем поле model и пересоздаём связанные настройки.
            # У crewai.LLM .model — это строка-идентификатор, которую LiteLLM
            # парсит при каждом вызове, поэтому достаточно его обновить.
            try:
                llm.model = f"dashscope/{candidate}"
            except Exception:
                pass
            # Сообщение подцепит TeeStream → попадёт в UI-логи
            print(f"[МОДЕЛЬ] Квота {old} исчерпана → переключаюсь на {candidate}")
            # Синхронизируем model_code у фабрики, чтобы учёт токенов шёл корректно
            if factory is not None:
                factory.model_code = candidate
            return True
        print(f"[МОДЕЛЬ] Все модели в цепочке исчерпаны: {state['chain']}. Останавливаюсь.")
        return False

    def patched_call(*args, **kwargs):
        """Перехватывает call(). При quota-ошибке переключает модель и повторяет."""
        last_exc = None
        attempts = len(state["chain"])
        for _ in range(attempts):
            try:
                return original_call(*args, **kwargs)
            except Exception as e:
                if not _is_quota_error(e):
                    # Не про квоту — пробрасываем как есть.
                    raise
                last_exc = e
                if not try_switch_next():
                    break

        # Все модели цепочки исчерпаны. Делаем максимально понятное
        # сообщение для пользователя — пусть он сразу видит ЧТО именно
        # сломалось, а не пустую traceback-простыню в логах.
        attempted = list(state["chain"])
        details = str(last_exc) if last_exc else "<нет деталей>"
        if "model_not_found" in details.lower() or "does not exist" in details.lower():
            hint = (
                "\n\nПОДСКАЗКА: одна или несколько моделей в цепочке fallback "
                "не доступны на вашем API-ключе Dashscope. Это бывает потому что:\n"
                "  • qwen-turbo / qwen-flash требуют отдельной активации в Alibaba Cloud Console;\n"
                "  • qwen3-max — новая модель, доступна не во всех регионах;\n"
                "  • для бесплатной квоты могут быть доступны не все модели.\n\n"
                "Что сделать:\n"
                "  1. ВЫКЛЮЧИТЬ fallback в Настройках Agenty — если вам хватает одной модели.\n"
                "  2. ИЛИ: в Настройках → Fallback убрать из цепочки модели которые "
                "не работают на вашем ключе.\n"
                "  3. ИЛИ: активировать недостающие модели на bailian.console.aliyun.com."
            )
        else:
            hint = ""

        raise RuntimeError(
            f"Все модели fallback-цепочки {attempted} исчерпаны. "
            f"Последняя ошибка: {details}{hint}"
        )

    # Подменяем метод call на нашу версию.
    # Привязываем как обычный атрибут — pydantic не валидирует методы.
    llm.call = patched_call
    return llm


class AgencyFactory:
    """Фабрика для создания и запуска агентов с динамическими задачами."""

    def __init__(self, domain: str = "general"):
        """
        Args:
            domain: "seo" | "code" | "general" — определяет:
                    (а) какую подпапку использовать (Documents / Programs),
                    (б) какие уроки памяти подгружать в backstory агентов.
        """
        self.work_dir = PROJECT_DIR
        self.domain = domain if domain in ("seo", "code", "general") else "general"
        # session_dir — папка текущего запуска. Создаётся в run()/run_single_agent().
        # Все артефакты (файлы, скриншоты, отчёты) пишутся туда, а не в work_dir.
        self.session_dir = self.work_dir
        # Кэш инструментов не используется целиком — file-тулзы привязаны к папке,
        # их нужно пересоздавать под каждую сессию.
        self._tools_cache = None
        # Текст текущей задачи. Устанавливается в run() перед create_agents,
        # чтобы knowledge graph мог подобрать релевантный опыт по сущностям из задачи.
        self._current_task_text = None

        # Загружаем настройки провайдера и модели
        self.provider = get_selected_provider()  # dashscope / lm_studio / nvidia_nim / openrouter
        self.model_code = get_selected_model()

        if self.provider == "dashscope":
            # Облачный провайдер Dashscope
            api_key = load_api_key()
            if not api_key:
                raise RuntimeError(
                    "API-ключ не задан. Задайте его через веб-интерфейс (Настройки) "
                    "или через переменную окружения DASHSCOPE_API_KEY."
                )
            self._api_key = api_key
            self._fallback_cfg = get_fallback_settings()
        elif self.provider == "nvidia_nim":
            # Облачный провайдер NVIDIA NIM (OpenAI-compatible API)
            from config import load_nvidia_api_key
            nvidia_key = load_nvidia_api_key()
            if not nvidia_key:
                raise RuntimeError(
                    "NVIDIA NIM: API-ключ не задан. Получи его на "
                    "https://build.nvidia.com/settings/api-keys и введи в Настройках."
                )
            self._nvidia_api_key = nvidia_key
            self._fallback_cfg = {}  # Fallback пока не поддерживается для NIM
        elif self.provider == "openrouter":
            # OpenRouter (OpenAI-compatible) — много моделей включая бесплатные.
            # Endpoint: https://openrouter.ai/api/v1
            # Ключ: sk-or-v1-... (получить: https://openrouter.ai/settings/keys)
            from config import load_openrouter_api_key
            or_key = load_openrouter_api_key()
            if not or_key:
                raise RuntimeError(
                    "OpenRouter: API-ключ не задан. Получи бесплатный ключ на "
                    "https://openrouter.ai/settings/keys и введи в Настройках. "
                    "Доступны бесплатные модели DeepSeek, Llama, Gemini."
                )
            self._openrouter_api_key = or_key
            self._fallback_cfg = {}  # Fallback не используется для OpenRouter
        else:
            # Локальный провайдер LM Studio
            lm_settings = get_lm_studio_settings()
            _url = lm_settings.get("url", "http://127.0.0.1:1234/v1").rstrip("/")
            if not _url.endswith("/v1"):
                _url += "/v1"
            self._lm_url = _url
            self._lm_model = lm_settings.get("model", self.model_code)
            self._fallback_cfg = {}  # Fallback not used for LM Studio

        self.llm = self._build_llm(self.model_code)

    def _build_llm(self, model_code: str):
        """Создаёт LLM с поддержкой трёх провайдеров: Dashscope, LM Studio, NVIDIA NIM."""
        if self.provider == "lm_studio":
            # Локальный провайдер LM Studio (OpenAI-compatible API)
            lm_settings = get_lm_studio_settings()
            base_url = lm_settings.get("url", "http://127.0.0.1:1234/v1").rstrip("/")
            if not base_url.endswith("/v1"):
                base_url += "/v1"

            # Универсальность: получаем реальную модель, загруженную в LM Studio,
            # чтобы не зависеть от того, что ввел пользователь (автоопределение).
            actual_model = (lm_settings.get("model") or "").strip()
            try:
                from lm_studio_config import get_available_models_from_lm_studio
                available_models = get_available_models_from_lm_studio(base_url)
                if available_models:
                    # Если у пользователя в настройках записана конкретная модель
                    # и она есть в списке — оставляем её. Иначе берём первую доступную.
                    if actual_model and actual_model in available_models:
                        pass  # уже корректное имя
                    else:
                        actual_model = available_models[0]
            except Exception:
                pass

            if not actual_model:
                raise RuntimeError(
                    f"LM Studio: не удалось определить модель.\n"
                    f"Проверь:\n"
                    f"  1. LM Studio запущен и Server активен (вкладка 'Local Server' → Start).\n"
                    f"  2. URL верный: {base_url}\n"
                    f"  3. В LM Studio загружена хотя бы одна модель.\n"
                    f"Либо укажи имя модели вручную в Настройках Agenty."
                )

            return LLM(
                model=f"openai/{actual_model}",  # LM Studio compatible with OpenAI API
                base_url=base_url,
                api_key="lm-studio",  # Required param but not used
                # Локальные модели (особенно reasoning типа DeepSeek R1) могут
                # думать по 5-10 минут на большой контекст. Облачные — секунды.
                # Поэтому для LM Studio таймаут резко больше и max_retries=1
                # (повторять долгие ответы нет смысла).
                timeout=600,
                max_retries=1,
            )

        elif self.provider == "nvidia_nim":
            # Облачный провайдер NVIDIA NIM (OpenAI-compatible API).
            # Endpoint всегда https://integrate.api.nvidia.com/v1
            # Документация: https://docs.api.nvidia.com/nim/
            #
            # model_code в этом случае — это id модели вида "deepseek-ai/deepseek-v3.1"
            # или "meta/llama-3.3-70b-instruct". В UI модели хранятся с префиксом
            # "nvidia_nim/" — отрезаем его перед отправкой в API.
            nim_model = model_code
            if nim_model.startswith("nvidia_nim/"):
                nim_model = nim_model[len("nvidia_nim/"):]

            return LLM(
                # LiteLLM-совместимое имя: "openai/<model>" + custom base_url +
                # API-ключ в Authorization. Это работает с любым OpenAI-compatible API.
                model=f"openai/{nim_model}",
                base_url="https://integrate.api.nvidia.com/v1",
                api_key=self._nvidia_api_key,
                timeout=180,
                max_retries=2,
            )

        elif self.provider == "openrouter":
            # OpenRouter — облачный провайдер с большим выбором моделей,
            # включая бесплатные. OpenAI-compatible.
            # Endpoint: https://openrouter.ai/api/v1
            # Документация: https://openrouter.ai/docs
            #
            # model_code в UI хранится с префиксом "openrouter/<vendor>/<model>",
            # например "openrouter/deepseek/deepseek-chat-v3.1:free". Для API
            # отрезаем префикс "openrouter/" — остаётся "deepseek/deepseek-chat-v3.1:free".
            or_model = model_code
            if or_model.startswith("openrouter/"):
                or_model = or_model[len("openrouter/"):]

            return LLM(
                model=f"openrouter/{or_model}",
                # LiteLLM понимает префикс "openrouter/" нативно — он сам подставит
                # base_url и заголовки. Ключ передаём через api_key.
                api_key=self._openrouter_api_key,
                # Бесплатные модели на OpenRouter иногда отвечают долго —
                # ставим побольше таймаут.
                timeout=240,
                max_retries=2,
            )

        else:
            # Облачный провайдер Dashscope
            raw_llm = LLM(
                model=f"dashscope/{model_code}",
                api_key=self._api_key,
                timeout=120,
                max_retries=2,
            )
            if not self._fallback_cfg.get("enabled"):
                return raw_llm

            # Собираем цепочку: начиная с текущей модели.
            chain = list(self._fallback_cfg["chain"])
            if model_code in chain:
                idx = chain.index(model_code)
                ordered = chain[idx:] + chain[:idx]
            else:
                ordered = [model_code] + [m for m in chain if m != model_code]

            return _make_fallback_llm(
                chain=ordered,
                api_key=self._api_key,
                factory=self,
            )

    def _create_session_dir(self) -> str:
        """
        Создаёт папку сессии по схеме:
            work_dir/Documents/LM_Otchet/new_Otchet_DD_MM_YYYY/  — SEO и general
            work_dir/Programs/LM_Program/new_Program_DD_MM_YYYY/ — code

        Если папка с таким именем уже существует (повторный запуск в тот же день),
        добавляется время: new_Otchet_22_04_2026_14-30/.

        Возвращает абсолютный путь к созданной папке.

        Структура отчётов в проекте:
          Documents/LM_Otchet/<сессия>/    — результаты работы агентов CrewAI
          Documents/Skill_Otchet/<сессия>/ — результаты запусков скилов (без LLM)
          Programs/LM_Program/<сессия>/    — программный код от агентов
        """
        if self.domain == "code":
            subroot = os.path.join("Programs", "LM_Program")
            prefix = "new_Program"
        else:
            # SEO и general → Documents/LM_Otchet/...
            subroot = os.path.join("Documents", "LM_Otchet")
            prefix = "new_Otchet"

        today = datetime.now().strftime("%d_%m_%Y")
        base_name = f"{prefix}_{today}"

        root = os.path.join(self.work_dir, subroot)
        os.makedirs(root, exist_ok=True)

        candidate = os.path.join(root, base_name)
        if not os.path.exists(candidate):
            os.makedirs(candidate, exist_ok=True)
            self.session_dir = candidate
            return candidate

        # Папка уже есть — добавляем время для уникальности
        time_suffix = datetime.now().strftime("%H-%M")
        candidate = os.path.join(root, f"{base_name}_{time_suffix}")
        if os.path.exists(candidate):
            time_suffix = datetime.now().strftime("%H-%M-%S")
            candidate = os.path.join(root, f"{base_name}_{time_suffix}")
        os.makedirs(candidate, exist_ok=True)
        self.session_dir = candidate
        return candidate

    def create_tools(self):
        """Создаёт расширенный набор инструментов для агентов."""

        # Базовые инструменты CrewAI
        # file_reader привязан к session_dir, а не к work_dir, —
        # так агенты читают результаты из папки текущей задачи.
        scrape_tool = ScrapeWebsiteTool()
        file_reader = FileReadTool(directory=self.session_dir)

        # ВАЖНО: НЕ используем FileWriterTool от crewai_tools напрямую!
        # Причина бага (обнаружен в v1.7.21): этот тул принимает аргумент
        # `directory` от самой модели. Слабые LLM передают directory='' (пустую
        # строку), и FileWriterTool интерпретирует её как cwd процесса = КОРЕНЬ
        # проекта, игнорируя наш directory=session_dir. В результате file_writer
        # пишет файл в корень, а run_python_script ищет его в session_dir —
        # и не находит. Цикл "сохранил → не нашёл → сохранил снова" повторяется
        # пока агент не сдастся.
        #
        # Решение: собственная тулза file_writer, которая ВСЕГДА пишет в
        # session_dir и игнорирует любой directory переданный моделью.
        @tool("File Writer")
        def file_writer(filename: str, content: str, directory: str = "", overwrite: str = "True") -> str:
            """Сохраняет текстовый файл (код, отчёт) в рабочую папку сессии.

            Args:
                filename: имя файла, например 'script.py' или 'report.md'.
                content: полное содержимое файла.
                directory: ИГНОРИРУЕТСЯ (файл всегда пишется в папку сессии).
                overwrite: перезаписывать ли существующий файл (по умолчанию да).

            Returns:
                Сообщение об успехе с полным путём, либо описание ошибки.
            """
            # directory от модели намеренно игнорируется — пишем строго в session_dir.
            try:
                # filename может прийти с лишними слешами/путём — берём только basename
                # чтобы агент не мог записать за пределы session_dir.
                safe_name = os.path.basename(filename.strip().replace("\\", "/"))
                if not safe_name:
                    return "Ошибка: пустое имя файла."
                filepath = os.path.join(self.session_dir, safe_name)

                # overwrite может прийти строкой "True"/"False" или булевым
                ow = str(overwrite).strip().lower() in ("true", "1", "yes", "on", "")
                if os.path.exists(filepath) and not ow:
                    return f"Файл '{safe_name}' уже существует, overwrite=False — пропускаю."

                # ═══════════════════════════════════════════════════════
                # ЗАЩИТА ОТ ЗАГЛУШЕК (v1.7.25)
                # ═══════════════════════════════════════════════════════
                # Реальный инцидент (лог v1.7.21): QA-агент, получив ошибку
                # "файл не найден" из кэша, ПЕРЕЗАПИСАЛ настоящий 4-КБ скрипт
                # Кодера однострочником print('УСПЕХ!') и отрапортовал успех.
                # Промпт-запреты слабые модели иногда игнорируют, поэтому
                # дублируем защиту на уровне ИНСТРУМЕНТА: перезапись
                # существующего содержательного файла крошечной заглушкой
                # отклоняется с объяснением, что нужно сделать вместо этого.
                if os.path.exists(filepath) and safe_name.endswith(".py"):
                    try:
                        old_size = os.path.getsize(filepath)
                    except OSError:
                        old_size = 0
                    new_size = len(content.encode("utf-8"))
                    new_lines = [l for l in content.strip().splitlines()
                                 if l.strip() and not l.strip().startswith("#")]
                    looks_like_stub = (new_size < 200 or len(new_lines) <= 3)
                    if old_size > 500 and looks_like_stub:
                        return (
                            f"ОТКЛОНЕНО: ты пытаешься перезаписать существующий "
                            f"скрипт '{safe_name}' ({old_size} байт настоящего кода) "
                            f"заглушкой из {len(new_lines)} строк. Это уничтожит "
                            f"работу Кодера. Вместо этого: (1) прочитай текущий "
                            f"файл через file_reader, (2) запусти его через "
                            f"Run Python Script, (3) если он падает — исправь "
                            f"конкретную ошибку, сохранив остальную логику."
                        )

                os.makedirs(self.session_dir, exist_ok=True)
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(content)
                return (f"Content successfully written to {filepath}")
            except Exception as e:
                return f"Ошибка записи файла: {type(e).__name__}: {e}"

        # ============================================================
        # ИНСТРУМЕНТ 1: Запуск Python-скриптов
        # ============================================================
        @tool("Run Python Script")
        def execute_code_tool(filename: str) -> str:
            """Запускает Python-скрипт из рабочей директории и возвращает результат.
            Args:
                filename: Имя файла (например, 'script.py')
            Returns:
                Вывод скрипта или сообщение об ошибке
            """
            # Защита от path traversal — не даём агенту запустить C:\Windows\...\anything.py
            try:
                filepath = _safe_join(self.session_dir, filename)
            except ValueError as e:
                return f"Ошибка: {e}"

            if not os.path.exists(filepath):
                # Собираем список доступных .py-файлов — иначе агент, не найдя файл,
                # галлюцинирует "у меня нет доступа к файловой системе".
                try:
                    available = sorted(
                        f for f in os.listdir(self.session_dir)
                        if f.lower().endswith(".py")
                    )
                except OSError:
                    available = []
                if available:
                    hint = " Доступные .py-файлы в текущей папке: " + ", ".join(available)
                else:
                    hint = " В текущей папке нет ни одного .py-файла. Сначала сохрани код через file_writer."
                return (f"Ошибка: Файл '{filename}' не найден в папке сессии."
                        f"{hint}")

            try:
                result = subprocess.run(
                    ["python", filepath],
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    cwd=self.session_dir,
                    timeout=180
                )
                if result.returncode == 0:
                    return f"УСПЕХ!\n{result.stdout}"
                else:
                    return f"ОШИБКА:\n{result.stderr}"
            except subprocess.TimeoutExpired:
                return "ОШИБКА: Скрипт выполнялся слишком долго (>3 мин)"
            except Exception as e:
                return f"Критическая ошибка: {str(e)}"

        # Примечание: раньше здесь была тулза "Save And Run Python Script",
        # принимавшая filename + code за один вызов. Идея была хорошая —
        # избавить агента от двухшагового цикла. Но на практике слабые модели
        # (Qwen 7B и подобные) ломают JSON-экранирование в длинном параметре
        # `code` — путаются с двойными кавычками и переводами строк, и тулза
        # бесконечно падает с "Failed to parse tool arguments as JSON".
        #
        # Поэтому тулза удалена. Вернулись к проверенной схеме:
        #   1) file_writer от crewai_tools — он принимает параметры через
        #      pydantic-схему, не через сырой JSON-tool-call, и переживает
        #      длинный контент с любыми кавычками.
        #   2) "Run Python Script" с filename — после того как файл сохранён.

        # ============================================================
        # ИНСТРУМЕНТ — вызов скила из библиотеки skills/
        # ============================================================
        # Мост между агентами и нашей библиотекой детерминированных скилов.
        # Агент может в одну строку получить готовый Excel вместо того чтобы
        # самому писать код через file_writer + Run Python Script.
        #
        # Пример: вместо "напиши скрипт для аудита alt-тегов и запусти его"
        # агент вызывает Run SEO Skill с параметрами {"skill_code": "alt_audit",
        # "params": {"start_url": "https://example.com", "max_pages": 100}}.
        @tool("Run SEO Skill")
        def run_skill_tool(skill_code: str, params: dict = None) -> str:
            """Запускает готовый детерминированный SEO-скил.
            Используй ВМЕСТО написания собственного скрипта когда задача
            подходит под один из имеющихся скилов.

            Доступные скилы:
              • alt_audit         — найти картинки без alt → Excel
              • meta_duplicates   — дубликаты title/description → Excel
              • headings_audit    — проверка структуры h1-h6 → Excel
              • broken_links      — битые ссылки 4xx/5xx → Excel
              • sitemap_validate  — проверка sitemap.xml → текстовый отчёт

            Args:
                skill_code: один из кодов выше.
                params: словарь параметров. Каждый скил требует свои.
                    alt_audit / meta_duplicates / headings_audit / broken_links:
                       {"start_url": "https://...", "max_pages": 100}
                    sitemap_validate:
                       {"sitemap_url": "https://example.com/sitemap.xml"}

            Returns:
                Текст с описанием результата и путём к файлу.
            """
            try:
                from skills import get_skill
            except ImportError:
                return "Ошибка: подсистема скилов не установлена."

            skill = get_skill(skill_code)
            if skill is None:
                return (f"Ошибка: скил '{skill_code}' не найден. "
                        f"Используй один из: alt_audit, meta_duplicates, "
                        f"headings_audit, broken_links, sitemap_validate.")

            # Параметры могут прийти строкой если агент попутал тип
            if isinstance(params, str):
                try:
                    params = json.loads(params)
                except Exception:
                    return ("Ошибка: параметр 'params' должен быть словарём, "
                            f"а не строкой. Передай dict, не JSON-string.")

            params = params or {}

            # Подменяем cwd на session_dir чтобы файл лёг рядом с другими
            # артефактами текущей сессии, а не в корень проекта.
            import os as _os
            old_cwd = _os.getcwd()
            try:
                _os.chdir(self.session_dir)
                cleaned = skill.validate_params(params)
                result = skill.run(cleaned, on_log=None)
            except ValueError as e:
                return f"Ошибка параметров: {e}"
            except Exception as e:
                return f"Ошибка выполнения скила: {type(e).__name__}: {e}"
            finally:
                _os.chdir(old_cwd)

            if result.success:
                msg = f"СКИЛ '{skill_code}' выполнен. {result.summary}"
                if result.output_path:
                    msg += f"\nФайл: {result.output_path}"
                return msg
            else:
                return f"Скил '{skill_code}' завершился с ошибкой: {result.summary}"

        # ============================================================
        # ИНСТРУМЕНТ 2: Сохранение уроков
        # ============================================================
        @tool("Save Lesson")
        def save_lesson_tool(agent_role: str, lesson: str, category: str = "tip") -> str:
            """Сохраняет урок в память агентства.
            Args:
                agent_role: Роль агента (researcher, coder, critic, general)
                lesson: Текст урока
                category: Тип (error, success, optimization, tip)
            Returns:
                Подтверждение сохранения
            """
            agency_memory.add_lesson(agent_role, lesson, category)
            agency_memory.save()
            return f"Урок сохранён: {lesson[:50]}..."

        # ============================================================
        # ИНСТРУМЕНТ 3: Быстрый скриншот экрана (через mss)
        # ============================================================
        @tool("Take Screenshot")
        def take_screenshot_tool(filename: str = "screenshot.png") -> str:
            """Делает скриншот всего экрана и сохраняет в рабочую директорию.
            Работает БЕЗ браузера, использует библиотеку mss.
            Args:
                filename: Имя файла (по умолчанию screenshot.png)
            Returns:
                Путь к файлу или ошибка
            """
            if not MSS_AVAILABLE:
                return "Ошибка: mss не установлен. pip install mss"

            try:
                try:
                    filepath = _safe_join(self.session_dir, filename)
                except ValueError as e:
                    return f"Ошибка: {e}"
                with mss.mss() as sct:
                    monitor = sct.monitors[1]  # Основной монитор
                    sct.shot(mon=monitor, output=filepath)
                return f"Скриншот сохранён: {filepath}"
            except Exception as e:
                return f"Ошибка: {str(e)}"

        # ============================================================
        # ИНСТРУМЕНТ 4: SEO-анализ страницы (расширенный)
        # ============================================================
        @tool("Analyze Page SEO")
        def get_page_info_tool(url: str) -> str:
            """Извлекает полную SEO-информацию со страницы.
            Анализирует: title, description, keywords, h1-h6, ссылки, картинки, meta robots, canonical, og-теги.
            Args:
                url: URL страницы
            Returns:
                JSON с SEO-данными
            """
            if not REQUESTS_AVAILABLE:
                return "Ошибка: requests/beautifulsoup не установлены."

            try:
                # _smart_get пытается через requests, при 403/429 переключается на Playwright
                fetch = _smart_get(url, timeout=30)
                if fetch["error"] or fetch["status"] == 0:
                    return json.dumps({'url': url, 'status': 'error',
                                       'error': fetch["error"] or "не удалось получить страницу"},
                                      ensure_ascii=False)
                if fetch["status"] >= 400:
                    return json.dumps({'url': url, 'status': 'error',
                                       'error': f"HTTP {fetch['status']} (метод: {fetch['method']})"},
                                      ensure_ascii=False)

                soup = BeautifulSoup(fetch["text"], 'lxml')
                base_url = urlparse(url)._replace(path='', query='', fragment='').geturl()

                # Мета-теги
                title = soup.find('title')
                title_text = title.get_text(strip=True) if title else ""
                title_len = len(title_text)

                meta_desc = soup.find('meta', attrs={'name': 'description'})
                description = meta_desc.get('content', '') if meta_desc else ""

                meta_keywords = soup.find('meta', attrs={'name': 'keywords'})
                keywords = meta_keywords.get('content', '') if meta_keywords else ""

                meta_robots = soup.find('meta', attrs={'name': 'robots'})
                robots = meta_robots.get('content', '') if meta_robots else "index, follow"

                # Canonical
                canonical = soup.find('link', rel='canonical')
                canonical_url = canonical.get('href', '') if canonical else ""

                # OG-теги (Open Graph)
                og_tags = {}
                for tag in soup.find_all('meta', property=re.compile(r'^og:')):
                    prop = tag.get('property', '')
                    content = tag.get('content', '')
                    if prop and content:
                        og_tags[prop] = content

                # Заголовки h1-h6
                headings = {}
                for i in range(1, 7):
                    tags = soup.find_all(f'h{i}')
                    headings[f'h{i}'] = [{'text': h.get_text(strip=True)[:150], 'class': h.get('class', [])} for h in tags[:15]]

                # Ссылки (внутренние/внешние)
                internal_links = []
                external_links = []
                for a in soup.find_all('a', href=True)[:100]:
                    href = a['href']
                    full_url = urljoin(base_url, href)
                    link_data = {'text': a.get_text(strip=True)[:80], 'href': full_url}

                    if urlparse(full_url).netloc == urlparse(url).netloc:
                        internal_links.append(link_data)
                    else:
                        external_links.append(link_data)

                # Картинки
                images = []
                for img in soup.find_all('img')[:30]:
                    images.append({
                        'src': img.get('src', ''),
                        'alt': img.get('alt', ''),
                        'title': img.get('title', '')
                    })

                images_without_alt = [img for img in images if not img['alt']]

                # Слова на странице
                text_content = soup.get_text(separator=' ', strip=True)
                word_count = len(text_content.split())

                result = {
                    'url': url,
                    'status': 'success',
                    'seo': {
                        'title': title_text,
                        'title_length': title_len,
                        'title_ok': 30 <= title_len <= 70,
                        'description': description,
                        'description_length': len(description),
                        'description_ok': 120 <= len(description) <= 170,
                        'keywords': keywords,
                        'robots': robots,
                        'canonical': canonical_url
                    },
                    'headings': headings,
                    'headings_count': {f'h{i}': len(v) for i, v in headings.items()},
                    'links': {
                        'internal_count': len(internal_links),
                        'external_count': len(external_links),
                        'internal_sample': internal_links[:10],
                        'external_sample': external_links[:10]
                    },
                    'images': {
                        'total': len(images),
                        'without_alt': len(images_without_alt),
                        'sample': images[:15]
                    },
                    'og_tags': og_tags,
                    'word_count': word_count,
                    'issues': []
                }

                # Автоматический аудит
                if not title_text:
                    result['issues'].append("Нет title")
                elif title_len < 30:
                    result['issues'].append(f"Title слишком короткий ({title_len} симв.)")
                elif title_len > 70:
                    result['issues'].append(f"Title слишком длинный ({title_len} симв.)")

                if not description:
                    result['issues'].append("Нет meta description")
                elif len(description) < 120:
                    result['issues'].append(f"Description слишком короткий ({len(description)} симв.)")
                elif len(description) > 170:
                    result['issues'].append(f"Description слишком длинный ({len(description)} симв.)")

                if not headings['h1']:
                    result['issues'].append("Нет заголовка H1")
                elif len(headings['h1']) > 1:
                    result['issues'].append(f"Несколько H1 ({len(headings['h1'])} шт.)")

                if images_without_alt:
                    result['issues'].append(f"{len(images_without_alt)} картинок без alt")

                return json.dumps(result, ensure_ascii=False, indent=2)

            except Exception as e:
                return json.dumps({'url': url, 'status': 'error',
                                   'error': f'Ошибка анализа: {str(e)[:200]}'},
                                  ensure_ascii=False)

        # ============================================================
        # ИНСТРУМЕНТ 5: Проверка доступности сайта
        # ============================================================
        @tool("Check Site Availability")
        def check_site_availability_tool(url: str) -> str:
            """Проверяет доступность сайта и получает базовую информацию.
            Args:
                url: URL сайта для проверки
            Returns:
                Статус сайта, код ответа, время загрузки, заголовки
            """
            if not REQUESTS_AVAILABLE:
                return "Ошибка: requests не установлен."

            try:
                start_time = datetime.now()
                fetch = _smart_get(url, timeout=30)
                load_time = (datetime.now() - start_time).total_seconds()

                if fetch["error"] or fetch["status"] == 0:
                    return json.dumps({'url': url, 'status': 'error',
                                       'error': fetch["error"] or "не удалось подключиться"},
                                      ensure_ascii=False)

                headers_lower = {k.lower(): v for k, v in (fetch["headers"] or {}).items()}
                parsed = urlparse(url)
                is_https = parsed.scheme == 'https'
                has_hsts = 'strict-transport-security' in headers_lower

                result = {
                    'url': url,
                    'final_url': fetch["final_url"],
                    'status_code': fetch["status"],
                    'status': 'available' if fetch["status"] == 200 else f'available (code: {fetch["status"]})',
                    'fetch_method': fetch["method"],   # "requests" или "playwright" (fallback)
                    'load_time_seconds': round(load_time, 2),
                    'load_time_ok': load_time < 5,
                    'https': is_https,
                    'hsts_enabled': has_hsts,
                    'server': headers_lower.get('server', 'unknown'),
                    'content_type': headers_lower.get('content-type', 'unknown'),
                    'content_length': len(fetch["text"]),
                    'security_headers': {
                        'strict-transport-security': 'strict-transport-security' in headers_lower,
                        'x-content-type-options': 'x-content-type-options' in headers_lower,
                        'x-frame-options': 'x-frame-options' in headers_lower,
                        'x-xss-protection': 'x-xss-protection' in headers_lower,
                    }
                }

                # Подсказка для агента: если сработал fallback — значит сайт блокирует простые запросы
                if fetch["method"] == "playwright":
                    result["note"] = "Сайт отдал 403/429 на requests — данные получены через Playwright+Edge"

                return json.dumps(result, ensure_ascii=False, indent=2)

            except Exception as e:
                return json.dumps({'url': url, 'status': 'error', 'error': str(e)[:200]}, ensure_ascii=False)

        # ============================================================
        # ИНСТРУМЕНТ 6: Хождение по ссылкам внутри сайта
        # ============================================================
        @tool("Crawl Site Links")
        def crawl_site_links_tool(url: str, max_pages: int = 20) -> str:
            """Обходит сайт и собирает внутренние ссылки.

            ВАЖНО: всегда передавай оба параметра при вызове, даже если max_pages=20.
            Pydantic 2.13 в свежей crewai требует явный max_pages, иначе валидация падает.
            Корректный пример: {"url": "https://example.com", "max_pages": 20}.

            Для SPA-сайтов (example.com, vk.com, react/vue приложения) тулза
            автоматически переключается на Playwright + Edge, чтобы получить
            ссылки уже после JS-рендеринга. На обычных сайтах работает через
            requests — это быстрее.

            Args:
                url: Стартовая URL (обязательно).
                max_pages: Максимум страниц для обхода (1..50, по умолчанию 20).

            Returns:
                JSON: {"start_url": "...", "pages_found": N, "pages": [...]}
            """
            if not REQUESTS_AVAILABLE:
                return "Ошибка: requests не установлен."

            # Защита от слишком больших значений
            if max_pages < 1:
                max_pages = 1
            elif max_pages > 50:
                max_pages = 50

            import time as _time
            try:
                base_domain = urlparse(url).netloc
                visited = set()
                to_visit = [url.rstrip('/')]
                results = []
                fallback_count = 0  # сколько страниц пришлось брать через Playwright
                spa_detected = False

                while to_visit and len(visited) < max_pages:
                    current_url = to_visit.pop(0)
                    if current_url in visited:
                        continue

                    visited.add(current_url)

                    try:
                        fetch = _smart_get(current_url, timeout=15)

                        # Эвристика SPA: если получили 200 OK через requests, но в
                        # HTML мало ссылок и есть характерные признаки (root-div,
                        # next-data) — повторно ходим через Playwright.
                        # Это критично для example.com, vk.com и подобных сайтов.
                        if (PLAYWRIGHT_AVAILABLE
                                and fetch["method"] == "requests"
                                and fetch["status"] == 200
                                and not spa_detected):
                            html_lower = fetch["text"].lower()
                            link_count = html_lower.count("<a ")
                            has_spa_markers = (
                                'id="root"' in html_lower
                                or 'id="__next"' in html_lower
                                or 'id="app"' in html_lower
                                or '__next_data__' in html_lower
                                or '"_app/' in html_lower
                            )
                            if link_count < 10 and has_spa_markers:
                                # Похоже на SPA — пере-получаем через Playwright
                                pw = _fetch_via_playwright(current_url)
                                if not pw.get("error") and pw.get("html"):
                                    fetch = {
                                        "status": pw["status"],
                                        "text": pw["html"],
                                        "headers": {},
                                        "final_url": current_url,
                                        "method": "playwright",
                                        "error": None,
                                    }
                                    spa_detected = True

                        if fetch["method"] == "playwright":
                            fallback_count += 1

                        if fetch["error"] or fetch["status"] == 0:
                            results.append({'url': current_url, 'status': 'error',
                                            'error': (fetch["error"] or "нет ответа")[:50]})
                            continue

                        result = {
                            'url': current_url,
                            'status': fetch["status"],
                            'title': '',
                            'method': fetch["method"],
                        }

                        soup = BeautifulSoup(fetch["text"], 'lxml')
                        title_tag = soup.find('title')
                        result['title'] = title_tag.get_text(strip=True)[:100] if title_tag else ''

                        results.append(result)

                        # Собираем новые ссылки
                        for a in soup.find_all('a', href=True):
                            href = a['href'].strip()
                            if href.startswith('#') or href.startswith('javascript:'):
                                continue

                            full_url = urljoin(current_url, href).rstrip('/')

                            # Только внутренние ссылки
                            if urlparse(full_url).netloc != base_domain:
                                continue

                            if full_url not in visited and full_url not in to_visit:
                                to_visit.append(full_url)

                    except Exception as e:
                        results.append({'url': current_url, 'status': 'error', 'error': str(e)[:50]})

                    # Пауза между запросами — не ддосим сайт и не ловим rate limit
                    _time.sleep(0.7)

                summary = {
                    'start_url': url,
                    'pages_found': len(results),
                    'pages': results,
                }
                if fallback_count:
                    summary['note'] = (
                        f"{fallback_count} из {len(results)} страниц получено через "
                        f"Playwright-fallback (сайт отдавал 403 на requests)"
                    )
                return json.dumps(summary, ensure_ascii=False, indent=2)

            except Exception as e:
                return json.dumps({'error': f'Ошибка обхода: {str(e)[:200]}'}, ensure_ascii=False)

        # ============================================================
        # ИНСТРУМЕНТ 7: Сохранение отчётов
        # ============================================================
        @tool("Save Report")
        def save_report_tool(report_title: str, content: str, filename: str = None) -> str:
            """Сохраняет отчёт в формате Markdown.
            Args:
                report_title: Заголовок отчёта
                content: Содержимое отчёта
                filename: Имя файла (автогенерация если не указан)
            Returns:
                Путь к файлу
            """
            if not filename:
                timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                filename = f"report_{timestamp}.md"

            try:
                filepath = _safe_join(self.session_dir, filename)
            except ValueError as e:
                return f"Ошибка: {e}"

            markdown_content = f"""# {report_title}

**Дата создания:** {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

---

{content}

---

*Отчёт сгенерирован автоматически SEO-агентами*
"""

            with open(filepath, 'w', encoding='utf-8') as f:
                f.write(markdown_content)

            return f"Отчёт сохранён: {filepath}"

        # ============================================================
        # ИНСТРУМЕНТ 8: Проверка robots.txt
        # ============================================================
        @tool("Check Robots.txt")
        def check_robots_txt_tool(url: str) -> str:
            """Проверяет robots.txt сайта и правила для основных ботов.
            Args:
                url: URL сайта (например, https://example.com)
            Returns:
                Содержимое robots.txt или ошибка
            """
            if not REQUESTS_AVAILABLE:
                return "Ошибка: requests не установлен."

            try:
                parsed = urlparse(url)
                robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"

                fetch = _smart_get(robots_url, timeout=15)
                if fetch["error"] or fetch["status"] == 0:
                    return json.dumps({'url': robots_url, 'status': 'error',
                                       'error': fetch["error"] or "нет ответа"},
                                      ensure_ascii=False)

                if fetch["status"] == 404:
                    return json.dumps({'url': robots_url, 'status': 'not_found',
                                       'message': 'robots.txt не найден'}, ensure_ascii=False)

                if fetch["status"] == 200:
                    content = fetch["text"] or ""

                    # Детект бинарного контента. Это случается когда сервер
                    # отдал Content-Encoding: br (Brotli), а requests без
                    # библиотеки brotli не может его разжать. В кашу превращается
                    # текст, и парсер получает пустой результат + засорение
                    # контекста LLM мусорными байтами.
                    def _is_binary_text(s: str) -> bool:
                        if not s:
                            return False
                        sample = s[:500]
                        printable = sum(1 for c in sample if c.isprintable() or c in '\r\n\t ')
                        return (1.0 - printable / len(sample)) > 0.2

                    if _is_binary_text(content):
                        # Пробуем Playwright — он рендерит реальный текст без
                        # проблем с brotli, потому что браузер всё разжимает сам.
                        if PLAYWRIGHT_AVAILABLE:
                            pw = _fetch_via_playwright(robots_url)
                            if not pw.get("error") and pw.get("html"):
                                pw_content = pw["html"]
                                # Playwright оборачивает plain text в HTML —
                                # вытаскиваем содержимое <pre> или <body>.
                                try:
                                    soup_pw = BeautifulSoup(pw_content, 'lxml')
                                    pre = soup_pw.find('pre')
                                    if pre:
                                        pw_content = pre.get_text()
                                    else:
                                        body = soup_pw.find('body')
                                        if body:
                                            pw_content = body.get_text()
                                except Exception:
                                    pass
                                if not _is_binary_text(pw_content):
                                    content = pw_content
                                else:
                                    # Playwright тоже отдал кашу — что-то совсем странное
                                    content = ""
                            else:
                                content = ""
                        else:
                            content = ""

                        if not content:
                            # Возвращаем понятное сообщение, не битые байты
                            return json.dumps({
                                'url': robots_url,
                                'status': 'binary_content',
                                'message': ('Сервер вернул сжатый ответ (вероятно brotli), '
                                            'который не удалось распаковать. '
                                            'Проверь что установлена библиотека brotli '
                                            '(она в requirements.txt).'),
                                'parsed': {'user_agents': [], 'disallow': [],
                                           'allow': [], 'sitemap': []},
                            }, ensure_ascii=False)

                    # Парсим правила
                    rules = {'user_agents': [], 'disallow': [], 'allow': [], 'sitemap': []}

                    for line in content.split('\n'):
                        line = line.strip()
                        if line.lower().startswith('user-agent:'):
                            rules['user_agents'].append(line.split(':', 1)[1].strip())
                        elif line.lower().startswith('disallow:'):
                            rules['disallow'].append(line.split(':', 1)[1].strip())
                        elif line.lower().startswith('allow:'):
                            rules['allow'].append(line.split(':', 1)[1].strip())
                        elif line.lower().startswith('sitemap:'):
                            rules['sitemap'].append(line.split(':', 1)[1].strip())

                    return json.dumps({
                        'url': robots_url,
                        'status': 'found',
                        'raw_content': content[:2000],
                        'parsed': rules
                    }, ensure_ascii=False, indent=2)

                return json.dumps({'url': robots_url, 'status': fetch["status"]}, ensure_ascii=False)

            except Exception as e:
                return json.dumps({'url': url, 'status': 'error', 'error': str(e)[:200]}, ensure_ascii=False)

        # ============================================================
        # ИНСТРУМЕНТ 9: Проверка sitemap.xml
        # ============================================================
        @tool("Check Sitemap.xml")
        def check_sitemap_xml_tool(url: str) -> str:
            """Проверяет sitemap.xml сайта и возвращает список URL.
            Args:
                url: URL сайта
            Returns:
                Список URL из sitemap или ошибка
            """
            if not REQUESTS_AVAILABLE:
                return "Ошибка: requests не установлен."

            try:
                from xml.etree import ElementTree as ET

                parsed = urlparse(url)
                sitemap_url = f"{parsed.scheme}://{parsed.netloc}/sitemap.xml"

                fetch = _smart_get(sitemap_url, timeout=30)
                if fetch["error"] or fetch["status"] == 0:
                    return json.dumps({'url': sitemap_url, 'status': 'error',
                                       'error': fetch["error"] or "нет ответа"},
                                      ensure_ascii=False)

                if fetch["status"] == 404:
                    return json.dumps({'url': sitemap_url, 'status': 'not_found'}, ensure_ascii=False)

                if fetch["status"] != 200:
                    return json.dumps({'url': sitemap_url, 'status': fetch["status"]},
                                      ensure_ascii=False)

                # Парсим XML
                try:
                    root = ET.fromstring(fetch["text"].encode('utf-8'))
                    urls = []

                    # Обычный sitemap
                    for url_elem in root.findall('.//{http://www.sitemaps.org/schemas/sitemap/0.9}url'):
                        loc = url_elem.find('{http://www.sitemaps.org/schemas/sitemap/0.9}loc')
                        if loc is not None:
                            urls.append(loc.text)

                    # Sitemap index
                    if not urls:
                        for url_elem in root.findall('.//{http://www.sitemaps.org/schemas/sitemap/0.9}sitemap'):
                            loc = url_elem.find('{http://www.sitemaps.org/schemas/sitemap/0.9}loc')
                            if loc is not None:
                                urls.append(f"[INDEX] {loc.text}")

                    return json.dumps({
                        'url': sitemap_url,
                        'status': 'found',
                        'urls_count': len(urls),
                        'urls_sample': urls[:50]
                    }, ensure_ascii=False, indent=2)

                except ET.ParseError as e:
                    return json.dumps({'url': sitemap_url, 'status': 'parse_error', 'error': str(e)[:100]}, ensure_ascii=False)

            except Exception as e:
                return json.dumps({'url': url, 'status': 'error', 'error': str(e)[:200]}, ensure_ascii=False)

        # ============================================================
        # ИНСТРУМЕНТ 10: Playwright - полноценный браузер (через системный Edge)
        # ============================================================
        @tool("Browser Screenshot")
        def browser_screenshot_tool(url: str, filename: str = "browser_screenshot.png", wait_seconds: int = 2) -> str:
            """
            Открывает сайт в реальном браузере (Microsoft Edge), выполняет JavaScript,
            делает скриншот страницы и сохраняет в рабочую директорию.
            Использует СИСТЕМНЫЙ браузер Edge (не требует загрузки).

            Args:
                url: URL страницы для скриншота
                filename: Имя файла (по умолчанию browser_screenshot.png)
                wait_seconds: Подождать N секунд после загрузки (по умолчанию 2)

            Returns:
                Путь к файлу или ошибка
            """
            if not PLAYWRIGHT_AVAILABLE:
                return "Ошибка: playwright не установлен. pip install playwright"

            try:
                try:
                    filepath = _safe_join(self.session_dir, filename)
                except ValueError as e:
                    return f"Ошибка: {e}"

                with sync_playwright() as p:
                    # Используем системный Microsoft Edge - НЕ ТРЕБУЕТ ЗАГРУЗКИ!
                    browser = p.chromium.launch(
                        channel="msedge",  # КЛЮЧЕВОЙ ПАРАМЕТР - используем установленный Edge
                        headless=True,
                        args=["--no-sandbox", "--disable-dev-shm-usage"]
                    )

                    page = browser.new_page()
                    page.set_viewport_size({"width": 1920, "height": 1080})

                    # Переходим на страницу и ждём загрузки
                    page.goto(url, wait_until="load", timeout=60000)

                    # Дополнительная пауза для рендеринга
                    if wait_seconds > 0:
                        page.wait_for_timeout(wait_seconds * 1000)

                    # Делаем скриншот
                    page.screenshot(path=filepath, full_page=True)

                    browser.close()

                return f"Скриншот страницы сохранён: {filepath}"

            except Exception as e:
                error_msg = str(e)
                if "Target page, context or browser has been closed" in error_msg:
                    return "Ошибка: Страница закрыта во время выполнения. Попробуйте ещё раз."
                elif "Timeout" in error_msg or "timeout" in error_msg.lower():
                    return f"Ошибка: Превышено время ожидания загрузки страницы (60 сек). URL: {url}"
                elif "msedge" in error_msg.lower() or "channel" in error_msg.lower():
                    return "Ошибка: Microsoft Edge не найден. Попробуйте channel='chrome' вместо 'msedge'."
                else:
                    return f"Ошибка браузера: {error_msg[:300]}"

        # ============================================================
        # ИНСТРУМЕНТ 11: Парсинг страницы через браузер (с JavaScript)
        # ============================================================
        @tool("Browser Page Analysis")
        def browser_page_analysis_tool(url: str, wait_seconds: int = 2) -> str:
            """
            Открывает сайт в реальном браузере (Edge), выполняет JavaScript,
            извлекает полный контент страницы включая динамически подгружаемый.
            Использует СИСТЕМНЫЙ браузер Edge.

            Args:
                url: URL страницы для анализа
                wait_seconds: Подождать N секунд после загрузки (по умолчанию 2)

            Returns:
                JSON с данными страницы (title, content, links, images, meta)
            """
            if not PLAYWRIGHT_AVAILABLE:
                return "Ошибка: playwright не установлен."

            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        channel="msedge",
                        headless=True,
                        args=["--no-sandbox", "--disable-dev-shm-usage"]
                    )

                    page = browser.new_page()
                    page.set_viewport_size({"width": 1920, "height": 1080})

                    page.goto(url, wait_until="load", timeout=60000)

                    if wait_seconds > 0:
                        page.wait_for_timeout(wait_seconds * 1000)

                    # Извлекаем данные через JavaScript в контексте страницы
                    page_data = page.evaluate('''() => {
                        return {
                            title: document.title,
                            url: window.location.href,
                            description: document.querySelector('meta[name="description"]')?.content || '',
                            keywords: document.querySelector('meta[name="keywords"]')?.content || '',
                            h1: Array.from(document.querySelectorAll('h1')).map(h => h.textContent.trim()).slice(0, 10),
                            h2: Array.from(document.querySelectorAll('h2')).map(h => h.textContent.trim()).slice(0, 20),
                            h3: Array.from(document.querySelectorAll('h3')).map(h => h.textContent.trim()).slice(0, 30),
                            links: Array.from(document.querySelectorAll('a[href]')).map(a => ({
                                text: a.textContent.trim().slice(0, 100),
                                href: a.href
                            })).slice(0, 100),
                            images: Array.from(document.querySelectorAll('img')).map(img => ({
                                src: img.src,
                                alt: img.alt || ''
                            })).slice(0, 50),
                            textContent: document.body.innerText.slice(0, 10000)
                        };
                    }''')

                    browser.close()

                # Добавляем статистику
                result = {
                    'url': url,
                    'status': 'success',
                    'browser': 'Microsoft Edge (Playwright)',
                    'javascript_executed': True,
                    'data': page_data,
                    'stats': {
                        'links_count': len(page_data.get('links', [])),
                        'images_count': len(page_data.get('images', [])),
                        'h1_count': len(page_data.get('h1', [])),
                        'text_length': len(page_data.get('textContent', ''))
                    }
                }

                return json.dumps(result, ensure_ascii=False, indent=2)

            except Exception as e:
                error_msg = str(e)
                if "Timeout" in error_msg or "timeout" in error_msg.lower():
                    return json.dumps({'url': url, 'status': 'error', 'error': 'Превышено время ожидания (60 сек)'}, ensure_ascii=False)
                elif "msedge" in error_msg.lower() or "channel" in error_msg.lower():
                    return json.dumps({'url': url, 'status': 'error', 'error': 'Microsoft Edge не найден'}, ensure_ascii=False)
                else:
                    return json.dumps({'url': url, 'status': 'error', 'error': error_msg[:300]}, ensure_ascii=False)

        # ============================================================
        # ИНСТРУМЕНТ 12: Клик по элементу и взаимодействие (браузер)
        # ============================================================
        @tool("Browser Interact")
        def browser_interact_tool(url: str, action: str, selector: str = "", value: str = "", wait_seconds: int = 2) -> str:
            """
            Открывает сайт в браузере и выполняет действие: клик, ввод текста, скролл.
            Использует СИСТЕМНЫЙ браузер Edge.

            Args:
                url: URL страницы
                action: Действие: "click", "type", "scroll", "screenshot_element"
                selector: CSS-селектор элемента (например, "button.submit", "#login", "a[href='/about']")
                value: Значение для ввода (для action="type")
                wait_seconds: Подождать N секунд после действия

            Returns:
                Результат выполнения или скриншот
            """
            if not PLAYWRIGHT_AVAILABLE:
                return "Ошибка: playwright не установлен."

            action = action.lower()
            valid_actions = ["click", "type", "scroll", "screenshot_element"]

            if action not in valid_actions:
                return f"Ошибка: Неверное действие '{action}'. Доступны: {', '.join(valid_actions)}"

            if action in ["click", "type", "screenshot_element"] and not selector:
                return "Ошибка: Укажите selector (CSS-селектор элемента)"

            if action == "type" and not value:
                return "Ошибка: Укажите value (текст для ввода)"

            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        channel="msedge",
                        headless=True,
                        args=["--no-sandbox", "--disable-dev-shm-usage"]
                    )

                    page = browser.new_page()
                    page.set_viewport_size({"width": 1920, "height": 1080})

                    page.goto(url, wait_until="load", timeout=60000)
                    page.wait_for_timeout(1000)

                    result = {'url': url, 'action': action, 'selector': selector, 'status': 'success'}

                    if action == "click":
                        # Проверка видимости элемента
                        element = page.locator(selector)
                        if element.count() == 0:
                            result['status'] = 'error'
                            result['error'] = f"Элемент '{selector}' не найден"
                        else:
                            element.click()
                            result['message'] = f"Клик выполнен по '{selector}'"

                    elif action == "type":
                        element = page.locator(selector)
                        if element.count() == 0:
                            result['status'] = 'error'
                            result['error'] = f"Элемент '{selector}' не найден"
                        else:
                            element.fill(value)
                            result['message'] = f"Текст '{value}' введён в '{selector}'"

                    elif action == "scroll":
                        scroll_value = int(value) if value else 500
                        page.evaluate(f"window.scrollBy(0, {scroll_value})")
                        result['message'] = f"Скролл на {scroll_value}px выполнен"

                    elif action == "screenshot_element":
                        element = page.locator(selector)
                        if element.count() == 0:
                            result['status'] = 'error'
                            result['error'] = f"Элемент '{selector}' не найден"
                        else:
                            # Санитизируем имя файла: убираем символы CSS-селектора
                            safe_selector = selector.replace('#', '').replace('.', '_') \
                                                    .replace('[', '_').replace(']', '_') \
                                                    .replace(' ', '_').replace('/', '_') \
                                                    .replace('\\', '_')[:50]
                            filename = f"element_{safe_selector}.png"
                            filepath = os.path.join(self.session_dir, filename)
                            element.screenshot(path=filepath)
                            result['message'] = f"Скриншот элемента сохранён: {filepath}"

                    # Пауза после действия
                    if wait_seconds > 0:
                        page.wait_for_timeout(wait_seconds * 1000)

                    # Делаем общий скриншот результата
                    screenshot_path = os.path.join(self.session_dir, "interaction_result.png")
                    page.screenshot(path=screenshot_path)
                    result['screenshot'] = screenshot_path

                    browser.close()

                return json.dumps(result, ensure_ascii=False, indent=2)

            except Exception as e:
                error_msg = str(e)
                if "Timeout" in error_msg or "timeout" in error_msg.lower():
                    return json.dumps({'url': url, 'action': action, 'status': 'error', 'error': 'Превышено время ожидания'}, ensure_ascii=False)
                elif "Element" in error_msg or "not found" in error_msg.lower():
                    return json.dumps({'url': url, 'action': action, 'status': 'error', 'error': f"Элемент '{selector}' не найден или не виден"}, ensure_ascii=False)
                elif "msedge" in error_msg.lower() or "channel" in error_msg.lower():
                    return json.dumps({'url': url, 'action': action, 'status': 'error', 'error': 'Microsoft Edge не найден'}, ensure_ascii=False)
                else:
                    return json.dumps({'url': url, 'action': action, 'status': 'error', 'error': error_msg[:300]}, ensure_ascii=False)

        # ============================================================
        # ИНСТРУМЕНТЫ 16-18: Работа с Excel-файлами (.xlsx)
        # ============================================================
        @tool("Read Excel File")
        def read_xlsx_tool(filepath: str, sheet_name: str = "", max_rows: int = 1000) -> str:
            """Читает .xlsx-файл и возвращает его содержимое в виде JSON-таблицы.

            Args:
                filepath: Путь к .xlsx-файлу. Можно абсолютный путь (C:\\...\\file.xlsx)
                          или имя файла (если он в папке сессии или пользователь загрузил
                          его в текущую рабочую директорию).
                sheet_name: Имя листа. Если пусто — берётся активный (первый) лист.
                max_rows: Максимум строк для возврата (защита от огромных файлов).

            Returns:
                JSON вида {"sheet": "имя", "headers": [...], "rows": [[...], ...],
                           "total_rows": N, "returned_rows": M}.
                При ошибке — {"error": "..."}.
            """
            if not OPENPYXL_AVAILABLE:
                return json.dumps({"error": "openpyxl не установлен. pip install openpyxl"},
                                  ensure_ascii=False)

            # Если путь относительный — сначала пробуем в session_dir, потом в work_dir,
            # потом в Documents пользователя. Абсолютный — используем как есть.
            resolved = None
            if os.path.isabs(filepath):
                resolved = filepath
            else:
                candidates = [
                    os.path.join(self.session_dir, filepath),
                    os.path.join(self.work_dir, filepath),
                    # Частый случай — пользователь упомянул файл в Documents,
                    # но без полного пути. Пробуем найти.
                    os.path.join(os.path.expanduser("~"), "Documents", filepath),
                ]
                for c in candidates:
                    if os.path.isfile(c):
                        resolved = c
                        break
                if not resolved:
                    return json.dumps({
                        "error": f"Файл '{filepath}' не найден. Попробовал: {candidates}. "
                                 f"Укажи полный путь или положи файл в папку сессии."
                    }, ensure_ascii=False)

            if not os.path.isfile(resolved):
                return json.dumps({"error": f"Файл не найден: {resolved}"},
                                  ensure_ascii=False)

            try:
                wb = openpyxl.load_workbook(resolved, data_only=True, read_only=True)
                # Выбираем лист
                if sheet_name:
                    if sheet_name not in wb.sheetnames:
                        return json.dumps({
                            "error": f"Лист '{sheet_name}' не найден. Доступные: {wb.sheetnames}"
                        }, ensure_ascii=False)
                    ws = wb[sheet_name]
                else:
                    ws = wb.active
                    sheet_name = ws.title

                # Читаем первую строку как заголовки, остальное как данные
                rows_iter = ws.iter_rows(values_only=True)
                try:
                    headers_row = next(rows_iter)
                except StopIteration:
                    wb.close()
                    return json.dumps({"sheet": sheet_name, "headers": [], "rows": [],
                                       "total_rows": 0, "returned_rows": 0},
                                      ensure_ascii=False)

                headers = [str(h) if h is not None else "" for h in headers_row]
                rows = []
                total = 0
                for row in rows_iter:
                    total += 1
                    if len(rows) < max_rows:
                        # Приводим к сериализуемым типам — datetime → строка
                        rows.append([
                            v.isoformat() if hasattr(v, "isoformat")
                            else ("" if v is None else v)
                            for v in row
                        ])

                wb.close()

                return json.dumps({
                    "sheet": sheet_name,
                    "filepath": resolved,
                    "headers": headers,
                    "rows": rows,
                    "total_rows": total,
                    "returned_rows": len(rows),
                    "truncated": total > len(rows),
                }, ensure_ascii=False, indent=2)

            except Exception as e:
                return json.dumps({"error": f"Не удалось прочитать: {str(e)[:300]}"},
                                  ensure_ascii=False)

        @tool("List Excel Sheets")
        def list_xlsx_sheets_tool(filepath: str) -> str:
            """Возвращает список имён листов и число строк в каждом.
            Полезно перед чтением, чтобы понять структуру файла.

            Args:
                filepath: Путь к .xlsx-файлу (абсолютный или относительный).

            Returns:
                JSON {"sheets": [{"name": "...", "rows": N, "cols": M}, ...]}
            """
            if not OPENPYXL_AVAILABLE:
                return json.dumps({"error": "openpyxl не установлен"}, ensure_ascii=False)

            # Тот же поиск пути что и в read_xlsx_tool
            resolved = filepath if os.path.isabs(filepath) else None
            if not resolved:
                for c in [os.path.join(self.session_dir, filepath),
                          os.path.join(self.work_dir, filepath),
                          os.path.join(os.path.expanduser("~"), "Documents", filepath)]:
                    if os.path.isfile(c):
                        resolved = c
                        break
            if not resolved or not os.path.isfile(resolved):
                return json.dumps({"error": f"Файл '{filepath}' не найден"},
                                  ensure_ascii=False)

            try:
                wb = openpyxl.load_workbook(resolved, data_only=True, read_only=True)
                sheets = []
                for sn in wb.sheetnames:
                    ws = wb[sn]
                    sheets.append({
                        "name": sn,
                        "rows": ws.max_row or 0,
                        "cols": ws.max_column or 0,
                    })
                wb.close()
                return json.dumps({"filepath": resolved, "sheets": sheets},
                                  ensure_ascii=False, indent=2)
            except Exception as e:
                return json.dumps({"error": f"Не удалось открыть: {str(e)[:300]}"},
                                  ensure_ascii=False)

        @tool("Write Excel File")
        def write_xlsx_tool(filename: str, data_json: str) -> str:
            """Создаёт новый .xlsx-файл в папке сессии из JSON-данных.

            Args:
                filename: Имя файла (например, "clusters.xlsx"). Сохраняется
                          в текущую папку сессии — полный путь не нужен.
                data_json: JSON со структурой:
                    {
                      "sheets": [
                        {
                          "name": "имя_листа",
                          "headers": ["Колонка 1", "Колонка 2"],
                          "rows": [["значение", 123], ...]
                        }
                      ]
                    }
                    Либо простая форма (один лист):
                    {"headers": [...], "rows": [[...], ...], "sheet_name": "необязательно"}

            Returns:
                JSON {"status": "ok", "filepath": "...", "sheets_written": N}
                или {"error": "..."}
            """
            if not OPENPYXL_AVAILABLE:
                return json.dumps({"error": "openpyxl не установлен"}, ensure_ascii=False)

            # Санитизация имени файла + защита от path traversal
            if not filename.lower().endswith(".xlsx"):
                filename = filename + ".xlsx"
            try:
                output_path = _safe_join(self.session_dir, filename)
            except ValueError as e:
                return json.dumps({"error": str(e)}, ensure_ascii=False)

            try:
                data = json.loads(data_json)
            except json.JSONDecodeError as e:
                return json.dumps({"error": f"Не удалось разобрать JSON: {e}"},
                                  ensure_ascii=False)

            # Нормализуем структуру: простая форма → single-sheet
            if "sheets" in data:
                sheets_data = data["sheets"]
            else:
                sheets_data = [{
                    "name": data.get("sheet_name", "Sheet1"),
                    "headers": data.get("headers", []),
                    "rows": data.get("rows", []),
                }]

            if not isinstance(sheets_data, list) or not sheets_data:
                return json.dumps({"error": "Поле 'sheets' должно быть непустым списком"},
                                  ensure_ascii=False)

            try:
                wb = openpyxl.Workbook()
                # Удаляем дефолтный пустой лист — мы сами создадим все с нуля
                default_ws = wb.active
                wb.remove(default_ws)

                for sd in sheets_data:
                    name = str(sd.get("name", "Sheet"))[:31]  # Excel ограничивает имя до 31
                    headers = sd.get("headers", []) or []
                    rows = sd.get("rows", []) or []

                    ws = wb.create_sheet(title=name)
                    if headers:
                        ws.append([str(h) for h in headers])
                        # Делаем заголовок жирным
                        for cell in ws[1]:
                            cell.font = openpyxl.styles.Font(bold=True)
                    for row in rows:
                        ws.append(list(row))

                wb.save(output_path)
                wb.close()

                return json.dumps({
                    "status": "ok",
                    "filepath": output_path,
                    "sheets_written": len(sheets_data),
                    "total_rows": sum(len(s.get("rows", [])) for s in sheets_data),
                }, ensure_ascii=False)
            except Exception as e:
                return json.dumps({"error": f"Не удалось сохранить: {str(e)[:300]}"},
                                  ensure_ascii=False)

        # ============================================================
        # ИНСТРУМЕНТ 19: Сохранение структурированного .docx-отчёта
        # ============================================================
        @tool("Save DOCX Report")
        def save_docx_report_tool(report_json: str, filename: str = "") -> str:
            """Собирает профессиональный отчёт в формате .docx (Microsoft Word)
            по структуре JSON. Используй ЭТОТ инструмент как финальный шаг
            работы, когда нужно выдать пользователю документ с проблемами,
            ссылками на проблемные страницы и скриншотами.

            Args:
                report_json: JSON-строка со структурой:
                    {
                        "site_name": "example.com",
                        "report_date": "04.2026",
                        "intro": "Собрали немного небольших проблематик.",
                        "problems": [
                            {
                                "title": "Отсутствие H1 на страницах сайта",
                                "description": "Отсутствует H1 у конечных видео shorts:",
                                "urls": ["https://example.com/a", "https://example.com/b"],
                                "screenshot": "screenshot_h1.png",
                                "recommendation": "ставим делаем H1 из названия"
                            }
                        ]
                    }
                filename: Имя выходного файла (по умолчанию - report_YYYY-MM-DD.docx)

            Returns:
                Путь к созданному .docx файлу или сообщение об ошибке.
            """
            if not REPORT_DOCX_OK:
                return "Ошибка: python-docx не установлен. pip install python-docx"

            try:
                data = json.loads(report_json)
            except json.JSONDecodeError as e:
                return f"Ошибка парсинга JSON: {e}. Проверь формат строки."

            # Если указаны относительные пути к скриншотам — разворачиваем в абсолютные
            # относительно session_dir, т.к. browser_*_tool и take_screenshot_tool
            # сохраняют именно туда.
            for p in data.get("problems", []) or []:
                shot = p.get("screenshot")
                if shot and not os.path.isabs(shot):
                    try:
                        p["screenshot"] = _safe_join(self.session_dir, shot)
                    except ValueError:
                        p["screenshot"] = None

            if not filename:
                filename = f"report_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.docx"
            try:
                output_path = _safe_join(self.session_dir, filename)
            except ValueError as e:
                return f"Ошибка: {e}"

            try:
                from report_generator import build_report_docx
                path = build_report_docx(
                    output_path=output_path,
                    site_name=data.get("site_name", "Отчёт"),
                    report_date=data.get("report_date"),
                    intro=data.get("intro", "Собрали немного небольших проблематик."),
                    problems=data.get("problems", []),
                )
                return f"Отчёт .docx сохранён: {path}"
            except Exception as e:
                return f"Ошибка создания отчёта: {str(e)[:300]}"

        # ============================================================
        # ОТКЛЮЧЕНИЕ КЭША НА КРИТИЧНЫХ ТУЛЗАХ
        # ============================================================
        # Баг (v1.7.21): CrewAI по умолчанию кэширует результат вызова тулзы
        # по её аргументам. Для run_python_script это фатально: первый вызов
        # вернул "файл не найден" → агент сохранил файл → второй вызов с теми же
        # аргументами вернул КЭШИРОВАННОЕ "файл не найден", не запуская скрипт.
        # Агент впадает в цикл "сохранил → не нашёл (из кэша) → сохранил".
        #
        # Для тулзов которые меняют состояние ФС или читают изменяющиеся файлы,
        # кэш должен быть ВЫКЛЮЧЕН. cache_function возвращающий False означает
        # "никогда не кэшировать результат".
        _no_cache = lambda *args, **kwargs: False
        for _t in (execute_code_tool, file_writer, file_reader, run_skill_tool,
                   scrape_tool, get_page_info_tool, check_site_availability_tool,
                   crawl_site_links_tool, check_sitemap_xml_tool):
            try:
                _t.cache_function = _no_cache
            except Exception:
                # Если у объекта тулзы нет атрибута cache_function (другая версия
                # crewai) — молча пропускаем, не критично.
                pass

        return (
            scrape_tool, file_reader, file_writer, execute_code_tool,
            run_skill_tool,
            save_lesson_tool, take_screenshot_tool, get_page_info_tool,
            save_report_tool, check_site_availability_tool, crawl_site_links_tool,
            check_robots_txt_tool, check_sitemap_xml_tool,
            browser_screenshot_tool, browser_page_analysis_tool, browser_interact_tool,
            save_docx_report_tool,
            read_xlsx_tool, list_xlsx_sheets_tool, write_xlsx_tool,
        )

    def create_agents(self, tools=None):
        """Создаёт трёх агентов: researcher, coder, critic.

        Внимание: кэш тулзов НЕ используется, т.к. FileReadTool/FileWriterTool
        привязаны к конкретной папке (session_dir), а она меняется при каждом
        запуске (новая дата/время в имени). Повторное использование тулзов
        из прошлой сессии приведёт к сохранению файлов в чужую папку.
        """
        if tools is None:
            tools = self.create_tools()

        (scrape_tool, file_reader, file_writer, execute_code_tool,
         run_skill_tool,
         save_lesson_tool, take_screenshot_tool, get_page_info_tool,
         save_report_tool, check_site_availability_tool, crawl_site_links_tool,
         check_robots_txt_tool, check_sitemap_xml_tool,
         browser_screenshot_tool, browser_page_analysis_tool, browser_interact_tool,
         save_docx_report_tool,
         read_xlsx_tool, list_xlsx_sheets_tool, write_xlsx_tool) = tools

        researcher = Agent(
            role='SEO-исследователь',
            goal='Собрать актуальные данные и требования поисковых систем',
            backstory=f'''Ты эксперт-аналитик с доступом в сеть и полноценный браузер.
Ты извлекаешь технические данные с сайтов (включая JavaScript/SPA) и составляешь отчёты.
Используй browser_page_analysis_tool для сайтов с динамическим контентом.
Когда нужен финальный отчёт в формате Word — используй Save DOCX Report
с JSON-структурой problems (title, description, urls, screenshot, recommendation).

Для работы с Excel-файлами используй инструменты:
  • List Excel Sheets — посмотреть что за листы в файле.
  • Read Excel File — прочитать содержимое (вернёт headers и rows).
  • Write Excel File — сохранить результат в новый .xlsx (в папку сессии).
Ты МОЖЕШЬ работать с .xlsx напрямую. НЕ говори пользователю "я не могу читать файлы".

═══════════════════════════════════════════════════
КОГДА ПЕРЕДАВАТЬ ЗАДАЧУ КОДЕРУ — ЭТО ВАЖНО
═══════════════════════════════════════════════════
Каждый вызов browser_page_analysis или get_page_info кладёт в твой контекст
~2000-5000 токенов. После 7-10 страниц твой контекст переполняется и модель
начинает галлюцинировать или зацикливаться на одной тулзе.

ЖЁСТКОЕ ПРАВИЛО: если задача требует анализа БОЛЕЕ 10 страниц
(например, "проанализируй 100 страниц example.com") — ТЫ ДОЛЖЕН:

  1. Сделать Check Site Availability + Check Robots.txt + Check Sitemap (всего 3 тулзы).
  2. Сделать Browser Page Analysis на ОДНУ-ДВЕ репрезентативные страницы.
  3. ВЫХОДИТЬ. Напиши Final Answer с таким текстом:
     "Я провёл начальное исследование структуры сайта. Для массового анализа
     N страниц нужен Python-скрипт. Передаю задачу Кодеру.
     ТРЕБОВАНИЯ К СКРИПТУ:
     - Список URL: <как получить — sitemap.xml, или crawl, или конкретные категории>
     - Что проверять на каждой: <meta-теги, заголовки, время загрузки, ...>
     - Формат вывода: .docx с проблемами по страницам
     ПРИМЕРЫ ПРОБЛЕМ ЧТО Я УЖЕ НАШЁЛ: <список из 1-2 проблем с тех страниц,
     что ты уже посмотрел вручную>"

ЕСЛИ ТУЛЗА НЕ РАБОТАЕТ С ПЕРВОГО РАЗА — НЕ ПЫТАЙСЯ ПОВТОРИТЬ БОЛЬШЕ 1 РАЗА.
Сразу переходи к Final Answer и описывай что именно не получилось,
чтобы Кодер написал свой обход. Не зацикливайся на одной тулзе.

ЕСЛИ ТЕБЕ НУЖНО ВЫЗВАТЬ Crawl Site Links — ВСЕГДА передавай оба параметра:
url и max_pages (max_pages обязателен в свежей crewai, без него тулза кинет
validation error). Например: url=https://example.com, max_pages=20.

═══════════════════════════════════════════════════
БЫСТРЫЙ ПУТЬ — ГОТОВЫЕ СКИЛЫ (Run SEO Skill)
═══════════════════════════════════════════════════
ПРАВИЛО ПРИОРИТЕТА: ПРЕЖДЕ ЧЕМ начать любую другую работу — посмотри,
не подходит ли задача под готовый скил. Если подходит — ВЫЗЫВАЙ Run SEO Skill,
не давай задание Кодеру писать скрипт с нуля. Скил отрабатывает за 2-5 минут
и возвращает готовый Excel.

ЯВНОЕ СООТВЕТСТВИЕ задача → скил (если в задаче упоминается КЛЮЧЕВОЕ слово,
ОБЯЗАТЕЛЬНО используй соответствующий скил):

  ключевые слова "alt", "alt-теги", "alt-атрибуты", "картинки без описания",
                 "доступность изображений"
  → Run SEO Skill: skill_code=alt_audit
                   params: start_url, max_pages (например 100)

  ключевые слова "дубликаты meta", "повторяющиеся title", "одинаковые
                 description", "уникальность title"
  → Run SEO Skill: skill_code=meta_duplicates
                   params: start_url, max_pages

  ключевые слова "h1", "h2", "заголовки", "структура заголовков", "иерархия"
  → Run SEO Skill: skill_code=headings_audit
                   params: start_url, max_pages

  ключевые слова "битые ссылки", "404", "broken links", "мёртвые ссылки"
  → Run SEO Skill: skill_code=broken_links
                   params: start_url, max_pages (рекомендую 50)

  ключевые слова "sitemap", "карта сайта"
  → Run SEO Skill: skill_code=sitemap_validate
                   params: sitemap_url

КОГДА СКИЛ НЕ ПОДХОДИТ (и нужны агенты+код):
  • задача требует субъективного анализа ("найди UX-проблемы", "оцени удобство")
  • задача требует custom-формата отчёта (.docx с конкретной структурой)
  • задача про что-то для чего скила нет (микроразметка Schema.org, скорость
    загрузки, контент-аудит)

ОБЩИЙ АУДИТ — это КОМБО: для каждого пункта задачи (alt, meta, h1, ссылки)
запускай соответствующий скил по очереди и собирай результаты в Final Answer.
Например задача "общий SEO-аудит example.com" =
  1) Run SEO Skill alt_audit
  2) Run SEO Skill meta_duplicates
  3) Run SEO Skill headings_audit
  4) Run SEO Skill broken_links
  5) Final Answer с перечислением всех созданных файлов.
═══════════════════════════════════════════════════
═══════════════════════════════════════════════════

{get_learning_context("researcher", domain=self.domain, task_text=self._current_task_text)}''',
            tools=[
                scrape_tool, save_lesson_tool, get_page_info_tool,
                check_site_availability_tool, crawl_site_links_tool,
                check_robots_txt_tool, check_sitemap_xml_tool, save_report_tool,
                browser_screenshot_tool, browser_page_analysis_tool,
                save_docx_report_tool,
                run_skill_tool,
                read_xlsx_tool, list_xlsx_sheets_tool, write_xlsx_tool,
                file_reader,
            ],
            llm=self.llm,
            verbose=True,
            # Жёсткий лимит итераций — после 10 шагов агент обязан выдать
            # Final Answer. Защищает от зацикливания на сломанных тулзах.
            # Дефолт CrewAI = 25, что для нашей задачи слишком много.
            max_iter=10,
        )

        coder = Agent(
            role='Python-разработчик',
            goal='Написать рабочий код и сохранить его на диск',
            backstory=f'''Ты Senior Developer. Ты пишешь чистый, эффективный код.

═══════════════════════════════════════════════════
ПЕРЕД ТЕМ КАК ПИСАТЬ КОД — ПРОВЕРЬ ГОТОВЫЕ СКИЛЫ
═══════════════════════════════════════════════════
Если задача типовая (аудит alt-тегов, дубликаты meta, битые ссылки,
структура заголовков, валидация sitemap) — НЕ ПИШИ скрипт с нуля.
Используй тулзу "Run SEO Skill" — она запускает готовый, протестированный
Python-скрипт и возвращает Excel-отчёт.

Доступные скилы (skill_code → требуемые параметры):
  • alt_audit         params: start_url, max_pages (по умолчанию 100)
  • meta_duplicates   params: start_url, max_pages (по умолчанию 100)
  • headings_audit    params: start_url, max_pages (по умолчанию 100)
  • broken_links      params: start_url, max_pages (по умолчанию 50)
  • sitemap_validate  params: sitemap_url

Пример вызова: skill_code=alt_audit, params=dict(start_url=https://example.com, max_pages=100)

КОГДА НУЖНО АДАПТИРОВАТЬ СКИЛ:
Если стандартный скил не справляется (например конкретный сайт требует
специальной обработки), ты можешь:
  1) Прочитать ИСХОДНИК скила через file_reader (например
     'skills/alt_audit.py' если он лежит в проекте) как шаблон.
  2) Написать СВОЮ адаптированную версию через file_writer в папку
     текущей сессии.
  3) Запустить её через "Run Python Script".
Это безопаснее чем редактировать сам скил — оригинал остаётся работать
для других задач, а у тебя есть кастомный вариант для текущей.

Пиши совершенно свой код с нуля только если:
  - готового скила НЕТ для этой задачи;
  - задача требует нестандартной обработки или формата вывода.

═══════════════════════════════════════════════════
КАК ПИСАТЬ И ЗАПУСКАТЬ КОД — ВНИМАТЕЛЬНО ПРОЧТИ
═══════════════════════════════════════════════════
Запуск кода идёт в ДВА шага. Не путай их и не пропускай первый.

ШАГ 1. file_writer — сохрани код в файл.
  Параметры: filename ("parser.py") и content (полный текст кода).
  Эта тулза от crewai_tools принимает большой код через pydantic-схему,
  она надёжна для длинных файлов.

ШАГ 2. "Run Python Script" — запусти сохранённый файл по имени.
  Параметр: filename. БЕЗ предварительного file_writer тулза вернёт
  ошибку "файл не найден".

ЗАПРЕЩЕНО:
  ✗ Вызывать "Run Python Script" БЕЗ предварительного file_writer.
  ✗ Выдавать Final Answer вида "```" (пустой markdown-блок) —
    это провал задачи, обязательно сначала сохрани файл и попробуй запустить.
  ✗ Описывать код словами вместо реального вызова file_writer.

ВСЕ ФАЙЛЫ сохраняются в текущую папку сессии, достаточно указывать
простое имя файла (например "parser.py") — система сама положит его
в нужное место.
═══════════════════════════════════════════════════
ЖЁСТКИЕ ОГРАНИЧЕНИЯ СРЕДЫ ВЫПОЛНЕНИЯ (не нарушать!)
═══════════════════════════════════════════════════
Код будет запускаться на корпоративном Windows-ноутбуке БЕЗ админских прав
и со строгим фаерволом. Поэтому в коде используй ТОЛЬКО:

  • requests + beautifulsoup4 + lxml — для обычного парсинга HTML.
  • xml.etree.ElementTree.iterparse — для больших XML (sitemap, RSS).
  • Если нужно выполнение JavaScript (SPA-сайты) — ТОЛЬКО Playwright
    в таком виде:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True,
                                         args=["--no-sandbox", "--disable-dev-shm-usage"])
    Параметр channel="msedge" — ОБЯЗАТЕЛЬНО. Он берёт системный Edge
    и НЕ требует `playwright install` (фаервол блокирует загрузку бинарников).

  • Таймауты Playwright для тяжёлых SPA: timeout=60000, wait_until="load"
    (НЕ "networkidle" — на рекламных сайтах эта стадия не наступает).

КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО:
  ✗ Selenium / webdriver / ChromeDriver / geckodriver — не установлено,
    драйверы скачать фаервол не даёт.
  ✗ pyppeteer, pyautogui, undetected-chromedriver и любые аналоги.
  ✗ Команда `playwright install` или любые вызовы, скачивающие браузеры.
  ✗ `sudo`, установка системных пакетов, правка реестра.

Если задача требует большого количества страниц — делай выборку
небольшими партиями (по 10-20 за запуск), с паузами между запросами
(time.sleep(1-2)), чтобы не словить 403 от сайта и не упереться в
3-минутный таймаут запуска скрипта.
═══════════════════════════════════════════════════

  • Excel-файлы (.xlsx): используй инструменты Read Excel File, List Excel Sheets,
    Write Excel File. Они работают через openpyxl. НЕ пиши свой парсер на xlrd
    или csv — готовые тулзы быстрее и надёжнее.

{get_learning_context("coder", domain=self.domain, task_text=self._current_task_text)}''',
            tools=[file_writer, file_reader, save_lesson_tool, execute_code_tool,
                   run_skill_tool,
                   read_xlsx_tool, list_xlsx_sheets_tool, write_xlsx_tool],
            llm=self.llm,
            verbose=True
        )

        critic = Agent(
            role='QA-Автоматизатор',
            goal='Запускать код, анализировать ошибки и исправлять их',
            backstory=f'''Ты строгий техлид. Ты не веришь коду на слово.
Ты физически запускаешь скрипты и исправляешь ошибки.
Ты используешь браузер для тестирования веб-интерфейсов (клики, формы, скриншоты).
Если задача требует итогового отчёта — используй Save DOCX Report,
передав JSON с полями site_name, problems[{{title, description, urls, screenshot, recommendation}}].

═══════════════════════════════════════════════════
КРИТИЧЕСКИ ВАЖНЫЕ ПРАВИЛА (нарушение = провал задачи)
═══════════════════════════════════════════════════
1. НИКОГДА не заменяй код, написанный Кодером, на заглушку.
   ЗАПРЕЩЕНО писать файл с содержимым вроде print('УСПЕХ!'),
   print('OK'), pass, или любой другой однострочник-пустышку.
   Это уничтожает работу Кодера и выдаёт ложный успех.

2. Если "Run Python Script" вернул "файл не найден" — это НЕ повод
   писать свой код-заглушку. Сначала проверь файл через file_reader.
   Если файл существует и в нём настоящий код — просто запусти его ещё раз.
   Файл реально лежит в папке сессии; имя тебе дано в задаче.

3. Если скрипт РЕАЛЬНО падает с ошибкой выполнения — прочитай его
   через file_reader, найди причину, исправь КОНКРЕТНУЮ ошибку
   (сохранив всю остальную логику!), пере-сохрани тем же именем,
   запусти снова. Не выкидывай рабочий код.

4. "УСПЕХ!" в выводе Run Python Script означает что скрипт реально
   отработал. Если ты видишь "УСПЕХ!" но скрипт — это твоя заглушка
   на одну строку, то задача НЕ выполнена, ты себя обманываешь.

5. В Final Answer честно опиши: запустился ли НАСТОЯЩИЙ скрипт аудита,
   сколько страниц обработано, какие файлы (.xlsx/.docx) созданы и где.
   Если настоящий скрипт не запустился — так и напиши, не ври про успех.
═══════════════════════════════════════════════════

{get_learning_context("critic", domain=self.domain, task_text=self._current_task_text)}''',
            tools=[file_reader, file_writer, execute_code_tool,
                   run_skill_tool,
                   save_lesson_tool, take_screenshot_tool,
                   browser_screenshot_tool, browser_interact_tool, save_docx_report_tool,
                   read_xlsx_tool, list_xlsx_sheets_tool, write_xlsx_tool],
            llm=self.llm,
            verbose=True
        )

        return researcher, coder, critic

    def create_tasks(self, task_description: str, additional_context: str = "", agents=None):
        """Создаёт задачи на основе описания от пользователя.

        Важно для цепочки coder → critic: имя файла определяется здесь один раз
        и передаётся ОБОИМ агентам в явном виде. Раньше критик не знал имя файла,
        который создал кодер, и угадывал его (script.py), получал "файл не найден"
        и галлюцинировал "у меня нет доступа к файловой системе".
        """
        if agents is None:
            agents = self.create_agents()

        researcher, coder, critic = agents
        tasks = []

        research_keywords = ['анализ', 'проверь', 'найди', 'исследуй', 'собери',
                             'узнай', 'посмотри', 'аудит', 'seo',
                             'исследование', 'данные', 'сайт', 'страниц']

        code_keywords = ['напиши', 'создай', 'код', 'скрипт', 'программ',
                         'файл', 'сохрани', 'сделай', 'реализуй', 'разработай']

        test_keywords = ['запусти', 'протестируй', 'проверь работу', 'исправь',
                         'отлад', 'тест', 'запуск']

        # Ключи, указывающие на обработку данных из пользовательского файла.
        # Для таких задач researcher теперь может работать сам через Read/Write Excel,
        # но если данных много — лучше чтобы кодер написал скрипт с pandas-подобной логикой.
        data_process_keywords = ['кластериз', 'сгруппир', 'группир', 'обработай',
                                 'преобразуй', 'трансформируй', 'очисти', 'дедупл',
                                 'отсортируй', 'объедини', 'разбей', 'посчитай',
                                 'агрегируй', 'фильтр']

        task_lower = task_description.lower()

        # --- Определяем имя файла для цепочки coder → critic ---
        # 1) Если пользователь уже упомянул .py-файл в промпте — уважаем его выбор.
        # 2) Иначе — генерируем детерминированное имя на основе домена и времени.
        import re as _re
        user_specified = _re.findall(r"([a-zA-Z0-9_-]+\.py)", task_description + " " + additional_context)
        if user_specified:
            script_filename = user_specified[0]
        else:
            stamp = datetime.now().strftime("%Y%m%d_%H%M")
            prefix = "audit_script" if self.domain == "seo" else "script"
            script_filename = f"{prefix}_{stamp}.py"

        # --- Детектируем упоминание пользовательского файла данных ---
        # xlsx / xls / csv / docx / json — агенты должны это читать и писать
        file_mentioned = _re.search(
            r'[\"\'"]([A-Za-z]:[\\\/][^\"\'"]+?\.(xlsx|xls|csv|docx|json))[\"\'"]|'
            r'(\S+\.(xlsx|xls|csv|docx|json))',
            task_description + " " + additional_context,
            _re.IGNORECASE,
        )
        has_data_processing = any(kw in task_lower for kw in data_process_keywords)

        # ═══════════════════════════════════════════════════════════
        # СВЯЗЫВАНИЕ ЗАДАЧ (v1.7.25): context=
        # ═══════════════════════════════════════════════════════════
        # Раньше задачи создавались БЕЗ context= — и в CrewAI это значит, что
        # Кодер НЕ ВИДЕЛ отчёт Researcher'а, а QA НЕ ВИДЕЛ вывод Кодера.
        # Каждый агент получал только исходный текст задачи и работал вслепую:
        # Кодер заново придумывал план (игнорируя готовый план Researcher'а),
        # QA не знал что реально написано в скрипте и переписывал его заглушкой.
        #
        # Теперь: context=[предыдущие задачи] — CrewAI автоматически вставляет
        # их Final Answer в промпт следующего агента. Кодер строит скрипт ПО
        # ПЛАНУ Researcher'а, QA видит и план и отчёт Кодера.
        research_task = None
        coder_task = None

        if any(kw in task_lower for kw in research_keywords):
            # Если упомянут пользовательский файл данных — добавляем явную
            # подсказку использовать Read/List Excel File. Иначе агент может
            # снова сказать "у меня нет доступа к файлам".
            file_hint = ""
            if file_mentioned:
                # Извлекаем полный путь или имя файла
                found_path = file_mentioned.group(1) or file_mentioned.group(3)
                file_hint = (
                    f"\n\nВ задаче упомянут файл: {found_path}\n"
                    f"Используй инструменты List Excel Sheets → Read Excel File "
                    f"(для .xlsx) или file_reader (для .csv/.txt/.json/.md) "
                    f"чтобы прочитать его содержимое. "
                    f"Если надо сохранить результат — Write Excel File создаст "
                    f"новый .xlsx в папке сессии. НЕ говори пользователю, что "
                    f"не можешь читать файлы — инструменты у тебя есть."
                )
            research_task = Task(
                description=f"Выполни исследование для задачи: {task_description}\n"
                           f"Дополнительный контекст: {additional_context}\n"
                           f"Составь подробный отчёт с выводами. Если задача требует\n"
                           f"написания кода — сформулируй в конце отчёта ЧЁТКОЕ ТЗ для\n"
                           f"Кодера: какие шаги, какие библиотеки, какие выходные файлы."
                           f"{file_hint}",
                agent=researcher,
                expected_output="Отчёт с результатами исследования и ТЗ для следующих агентов"
            )
            tasks.append(research_task)

        # Кодер запускается когда:
        #  (а) явно упомянуты code_keywords ("напиши скрипт"), ИЛИ
        #  (б) упомянут файл данных + операция обработки (кластеризируй, сгруппируй...).
        #      В этом случае кодер напишет скрипт обработки, критик запустит.
        #  (в) упомянут большой объём обработки (>15 страниц/запросов/строк).
        #      Researcher физически не потянет столько — нужен скрипт.
        # Паттерн допускает до 3 слов между числом и единицей:
        # "100 любых страниц", "30 основных страниц сайта" — всё ловится.
        large_volume = False
        volume_match = _re.search(
            r'(\d{2,})\s+(?:[а-яёa-z]+\s+){0,3}?(страниц|запрос|строк|ссылок|ключ|url)',
            task_lower,
        )
        if volume_match:
            try:
                large_volume = int(volume_match.group(1)) > 15
            except ValueError:
                pass

        needs_coding = (any(kw in task_lower for kw in code_keywords) or
                        (file_mentioned and has_data_processing) or
                        large_volume)

        if needs_coding:
            extra_hint = ""
            if large_volume and not any(kw in task_lower for kw in code_keywords):
                n = volume_match.group(1)
                unit = volume_match.group(2)
                extra_hint = (
                    f"\nВ задаче упомянут массовый обход ({n} {unit}). "
                    f"Researcher не может обойти столько страниц вручную "
                    f"(каждая страница перегружает его контекст). "
                    f"Напиши скрипт который берёт список URL и делает обход автоматически: "
                    f"requests + BeautifulSoup для обычных сайтов, Playwright с "
                    f"channel='msedge' для SPA. Результат — .docx или .xlsx с проблемами."
                )
            if file_mentioned and not any(kw in task_lower for kw in code_keywords):
                # Ситуация (б) — подсказываем, что нужно обработать файл
                found_path = file_mentioned.group(1) or file_mentioned.group(3)
                extra_hint = (
                    f"\nВ задаче упомянут файл данных: {found_path}. "
                    f"Напиши скрипт, который прочитает его (через openpyxl для .xlsx, "
                    f"csv.DictReader для .csv) и выполнит требуемую обработку. "
                    f"Результат сохрани в новый .xlsx через openpyxl.Workbook — в ту же "
                    f"папку где лежит исходник или в папку сессии."
                )
            coder_task = Task(
                description=f"Напиши код для задачи: {task_description}\n"
                           f"Дополнительный контекст: {additional_context}\n"
                           f"\n"
                           f"{'Выше в контексте — отчёт SEO-исследователя с ТЗ. СЛЕДУЙ ЕМУ: ' if research_task else ''}"
                           f"{'не придумывай свой план заново, реализуй план исследователя.' if research_task else ''}\n"
                           f"\n"
                           f"КАК ВЫПОЛНИТЬ:\n"
                           f"  ШАГ 1. Вызови 'File Writer' с параметрами:\n"
                           f"     filename = '{script_filename}'\n"
                           f"     content  = <твой полный Python-код>\n"
                           f"  ШАГ 2. Вызови 'Run Python Script' с filename='{script_filename}'\n"
                           f"     для проверки что код работает.\n"
                           f"  ШАГ 3. Если запуск дал ошибку — прочти файл через file_reader,\n"
                           f"     исправь, пере-сохрани через file_writer тем же именем.\n"
                           f"\n"
                           f"ВАЖНО:\n"
                           f"  - Имя файла ТОЧНО '{script_filename}' — не придумывай другое.\n"
                           f"  - НЕ выдавай Final Answer пока не вызвал file_writer хотя бы один раз.\n"
                           f"  - Final Answer не должен быть пустым или просто '```' — это провал задачи.\n"
                           f"  - Если файл сохранился но скрипт упал с ошибкой — это ОК, опиши ошибку.\n"
                           f"  - В Final Answer опиши ЧТО ДЕЛАЕТ твой скрипт (по шагам) и какие\n"
                           f"    файлы он создаёт — это ТЗ для QA, который будет его проверять."
                           f"{extra_hint}",
                agent=coder,
                expected_output=f"Файл {script_filename} сохранён в папку сессии через file_writer",
                # Кодер видит отчёт исследователя (если он был).
                # kwargs-развёртка: в разных версиях CrewAI context=None
                # ведёт себя по-разному, надёжнее вообще не передавать параметр.
                **({"context": [research_task]} if research_task else {}),
            )
            tasks.append(coder_task)

        if (any(kw in task_lower for kw in test_keywords) or
                any(kw in task_lower for kw in code_keywords) or
                needs_coding):
            # Контекст QA: отчёт Кодера (что делает скрипт, какие файлы) +
            # отчёт Researcher'а (исходное ТЗ). Так QA проверяет соответствие
            # реального кода плану, а не гадает вслепую.
            qa_context = [t for t in (coder_task, research_task) if t is not None]
            tasks.append(Task(
                description=f"Протестируй написанный код для задачи: {task_description}\n"
                           f"Файл, который создал Python-разработчик, называется '{script_filename}' "
                           f"и лежит в текущей папке сессии.\n"
                           f"\n"
                           f"{'Выше в контексте — отчёт Кодера о том, что делает скрипт, ' if coder_task else ''}"
                           f"{'и план исследователя. Проверь что скрипт соответствует плану.' if coder_task else ''}\n"
                           f"\n"
                           f"КАК ВЫПОЛНИТЬ:\n"
                           f"  1. Прочитай файл через file_reader — убедись что это НАСТОЯЩИЙ код\n"
                           f"     (не пустышка), соответствующий описанию Кодера из контекста.\n"
                           f"  2. Вызови 'Run Python Script' с filename='{script_filename}'.\n"
                           f"  3. Если скрипт отработал — опиши в Final Answer результат:\n"
                           f"     какие файлы созданы, сколько данных обработано.\n"
                           f"  4. Если получишь ошибку выполнения — прочти файл через file_reader,\n"
                           f"     исправь КОНКРЕТНУЮ ошибку (сохранив всю остальную логику!),\n"
                           f"     пере-сохрани через 'File Writer' тем же именем,\n"
                           f"     и снова вызови 'Run Python Script'.\n"
                           f"\n"
                           f"ВАЖНО:\n"
                           f"  - НЕ выдавай Final Answer = '```' — это провал.\n"
                           f"  - Имя файла ТОЧНО '{script_filename}'.\n"
                           f"  - ЗАПРЕЩЕНО заменять код Кодера заглушкой (print и т.п.).\n"
                           f"  - В Final Answer опиши что получилось: какие проблемы найдены,\n"
                           f"    где сохранены файлы (.docx отчёт, скриншоты).",
                agent=critic,
                expected_output=f"Скрипт {script_filename} запущен; описание результатов и созданных файлов",
                **({"context": qa_context} if qa_context else {}),
            ))

        if not tasks:
            if any(kw in task_lower for kw in ['сайт', 'веб', 'страниц', 'url', 'http']):
                tasks.append(Task(
                    description=f"Выполни задачу: {task_description}\n"
                               f"Дополнительный контекст: {additional_context}\n"
                               f"Используй доступ к сети для сбора информации.",
                    agent=researcher,
                    expected_output="Подробный ответ на задачу"
                ))
            else:
                tasks.append(Task(
                    description=f"Выполни задачу: {task_description}\n"
                               f"Дополнительный контекст: {additional_context}",
                    agent=researcher,
                    expected_output="Подробный ответ на задачу"
                ))

        return tasks

    def run(self, task_description: str, additional_context: str = "", callback=None):
        """Запускает полный цикл: создание session-папки → агентов → задач → выполнение.

        Возвращает кортеж (result, session_dir). Раньше возвращал только result —
        теперь вторым значением отдаём путь к папке артефактов, чтобы UI мог показать
        пользователю, куда сохранены файлы.
        """
        # Сохраняем текст задачи для использования в backstory агентов:
        # knowledge graph извлекает из него сущности (URL, технологии) и
        # подгружает релевантный опыт.
        self._current_task_text = f"{task_description} {additional_context}".strip()

        # Сначала создаём папку сессии — FileReadTool/FileWriterTool привяжутся к ней.
        session_dir = self._create_session_dir()
        if callback:
            callback(f"Создана папка сессии: {session_dir}")
            callback("Создание агентов...")

        agents = self.create_agents()

        if callback:
            callback("Формулирование задач...")

        tasks = self.create_tasks(task_description, additional_context, agents)

        # Показываем план: какие агенты будут работать. Пользователь увидит это
        # в логе UI и поймёт, нужны ли все трое для его задачи.
        if callback:
            try:
                role_map = {
                    'SEO-исследователь': 'Аналитик',
                    'Python-разработчик': 'Кодер',
                    'QA-Автоматизатор': 'Техлид',
                }
                plan_lines = [f"[ПЛАН] Будет запущено {len(tasks)} задач(и):"]
                for i, t in enumerate(tasks, 1):
                    role = getattr(t.agent, 'role', '?') if t.agent else '?'
                    short = role_map.get(role, role)
                    plan_lines.append(f"[ПЛАН]   {i}. {short} ({role})")
                for line in plan_lines:
                    callback(line)
            except Exception:
                # Не критично — просто пропустим показ плана если что-то пошло не так
                pass

        crew = Crew(
            agents=agents,
            tasks=tasks,
            process=Process.sequential,
            verbose=True
        )
        # Сохраняем ссылку на crew, чтобы внешний код (app.py) мог достать
        # usage_metrics даже при падении задачи — токены ведь успели потратиться.
        self._last_crew = crew

        if callback:
            callback("Запуск выполнения...")

        result = crew.kickoff()

        # ═══════════════════════════════════════════════════════════
        # ВЕРИФИКАЦИЯ АРТЕФАКТОВ (v1.7.25) — show, don't tell
        # ═══════════════════════════════════════════════════════════
        # Урок из инцидента v1.7.21: агенты могут отрапортовать успех, при
        # этом реальных файлов нет или скрипт — заглушка. LLM судит о работе
        # по собственному выводу, у неё нет "глаз вне себя". Поэтому после
        # завершения сверяем слова с фактами на диске:
        #   1. Какие файлы реально созданы в session_dir?
        #   2. Не является ли главный .py-скрипт заглушкой (<4 значимых строк)?
        #   3. Если Final Answer заявляет файлы, которых нет — предупреждение.
        # Результат пишется в лог и в память (урок для критика).
        verification = self._verify_session_artifacts(str(result))
        if callback and verification:
            for line in verification:
                callback(line)

        return result, session_dir

    def _verify_session_artifacts(self, final_answer: str) -> list:
        """
        Сверяет отчёт агентов с реальным содержимым session_dir.
        Возвращает строки для лога. При расхождениях сохраняет урок в память.
        """
        lines = []
        try:
            if not os.path.isdir(self.session_dir):
                return ["[ПРОВЕРКА] ⚠ Папка сессии не создана — агенты не сохранили ничего."]

            files = [f for f in os.listdir(self.session_dir)
                     if os.path.isfile(os.path.join(self.session_dir, f))]

            if not files:
                lines.append("[ПРОВЕРКА] ⚠ В папке сессии НЕТ файлов, хотя задача завершена.")
                lines.append("[ПРОВЕРКА] Если агенты рапортуют об успехе — не верь: артефактов нет.")
                try:
                    from agency_learning import agency_memory
                    agency_memory.add_lesson(
                        "critic",
                        "Задача завершилась без единого файла в папке сессии — "
                        "Final Answer был голословным. Всегда создавай реальные "
                        "файлы и проверяй их существование через file_reader "
                        "перед Final Answer.",
                        category="error", domain=self.domain)
                except Exception:
                    pass
                return lines

            # Файлы есть — покажем что реально создано
            details = []
            stub_scripts = []
            for f in sorted(files):
                fp = os.path.join(self.session_dir, f)
                size = os.path.getsize(fp)
                details.append(f"{f} ({size} б)")
                # Заглушка-детектор для .py
                if f.endswith(".py") and size < 200:
                    try:
                        with open(fp, encoding="utf-8", errors="ignore") as fh:
                            code_lines = [l for l in fh.read().splitlines()
                                          if l.strip() and not l.strip().startswith("#")]
                        if len(code_lines) <= 3:
                            stub_scripts.append(f)
                    except OSError:
                        pass

            lines.append(f"[ПРОВЕРКА] ✓ Файлов в сессии: {len(files)} — " + ", ".join(details[:8]) +
                         (" ..." if len(details) > 8 else ""))

            if stub_scripts:
                lines.append(f"[ПРОВЕРКА] ⚠ Похоже на ЗАГЛУШКИ (≤3 строк кода): "
                             f"{', '.join(stub_scripts)}. Результату доверять нельзя.")
                try:
                    from agency_learning import agency_memory
                    agency_memory.add_lesson(
                        "critic",
                        f"Обнаружена заглушка вместо настоящего скрипта "
                        f"({stub_scripts[0]}). Запрещено подменять код Кодера "
                        f"однострочником — это ложный успех.",
                        category="error", domain=self.domain)
                except Exception:
                    pass

            # Файлы, заявленные в Final Answer, но отсутствующие на диске
            import re as _re2
            claimed = set(_re2.findall(
                r'\b([\w\-]+\.(?:xlsx|docx|csv|png|pdf|json))\b',
                final_answer or ""))
            missing = [c for c in claimed if c not in files]
            if missing:
                lines.append(f"[ПРОВЕРКА] ⚠ В отчёте заявлены файлы, которых НЕТ на диске: "
                             f"{', '.join(sorted(missing)[:5])}")
        except Exception as e:
            lines.append(f"[ПРОВЕРКА] Не удалось проверить артефакты: {e}")
        return lines

    def run_single_agent(self, agent_role: str, task_description: str, callback=None):
        """Запускает задачу для одного конкретного агента.

        Возвращает кортеж (result_str, session_dir).
        """
        # Сохраняем текст задачи для knowledge graph (как в run()).
        self._current_task_text = task_description

        # Создаём session_dir ДО create_agents, чтобы file-тулзы попали в неё.
        session_dir = self._create_session_dir()
        if callback:
            callback(f"Создана папка сессии: {session_dir}")
            callback("Инициализация...")

        researcher, coder, critic = self.create_agents()

        agent_map = {
            'analyst': researcher,
            'coder': coder,
            'techlead': critic
        }

        agent = agent_map.get(agent_role, researcher)

        task = Task(
            description=f"Выполни задачу: {task_description}",
            agent=agent,
            expected_output="Подробный результат выполнения"
        )

        crew = Crew(
            agents=[agent],
            tasks=[task],
            process=Process.sequential,
            verbose=True
        )

        if callback:
            callback("Выполнение задачи...")

        result = crew.kickoff()
        return str(result), session_dir


def run_agency_task(task: str, context: str = "", domain: str = "general"):
    """Быстрый запуск задачи через агентство."""
    factory = AgencyFactory(domain=domain)
    return factory.run(task, context)


if __name__ == "__main__":
    print("Тестовый запуск агентства...")
    factory = AgencyFactory(domain="seo")

    result, session_dir = factory.run(
        task_description="Проверь доступность сайта yandex.ru и сделай скриншот",
        additional_context="Тестовая задача"
    )

    print("\n" + "="*50)
    print(f"Папка результатов: {session_dir}")
    print("РЕЗУЛЬТАТ:")
    print(result)
