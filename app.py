import sys
import os

# Отключаем телеметрию CrewAI для предотвращения таймаутов
os.environ["OTEL_SDK_DISABLED"] = "true"
os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"

import json
import threading
import traceback
from datetime import datetime
from typing import Optional, List

# Защита от падений из-за эмодзи
sys.stdout.reconfigure(encoding='utf-8')

from fastapi import FastAPI, Request, Form, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

# Импортируем компоненты агентства
from agency_learning import agency_memory, save_run_result
from config import (
    load_api_key, save_api_key, delete_api_key, mask_api_key,
    load_nvidia_api_key, save_nvidia_api_key, delete_nvidia_api_key, mask_nvidia_api_key,
    load_openrouter_api_key, save_openrouter_api_key, delete_openrouter_api_key, mask_openrouter_api_key,
    save_email_settings, get_email_settings, load_email_password,
    get_usage_settings, save_usage_settings,
    get_selected_model, save_selected_model, AVAILABLE_MODELS,
    get_fallback_settings, save_fallback_settings,
    get_selected_provider, save_selected_provider, AVAILABLE_PROVIDERS, DEFAULT_PROVIDER,
)
import usage_tracker

# Импорт настроек LM Studio
try:
    from lm_studio_config import (
        get_lm_studio_settings,
        save_lm_studio_settings,
        get_available_models_from_lm_studio,
        is_lm_studio_available,
        LM_STUDIO_DEFAULT_URL,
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
    LM_STUDIO_DEFAULT_URL = "http://127.0.0.1:1234/v1"

# AgencyFactory импортируется лениво — он может упасть при старте, если ключ не задан.
# Раньше это был блокер запуска сервера; теперь сервер поднимается всегда,
# а фабрика создаётся на момент запуска задачи.
AgencyFactory = None

def _get_factory_class():
    """Ленивая загрузка класса AgencyFactory. Импортирование модуля дорогое."""
    global AgencyFactory
    if AgencyFactory is None:
        from agency_core import AgencyFactory as _AF
        AgencyFactory = _AF
    return AgencyFactory

def _get_factory(domain: str = "general"):
    """Возвращает новый экземпляр AgencyFactory с указанным доменом."""
    return _get_factory_class()(domain=domain)


# Создаём приложение FastAPI
app = FastAPI(
    title="SEO Agency Control Panel",
    description="Веб-интерфейс для управления конгломератом SEO-агентов",
    version="1.1.0"
)

# Пути
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# work_dir — рабочая директория проекта (куда агенты сохраняют файлы).
# По умолчанию — та же папка, где лежит app.py. Переопределяется через env.
WORK_DIR = os.environ.get("AGENCY_WORKDIR") or BASE_DIR
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
STATIC_DIR = os.path.join(BASE_DIR, "static")

os.makedirs(TEMPLATES_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)

templates = Jinja2Templates(directory=TEMPLATES_DIR)

# ============================================================
# Потокобезопасное состояние текущей задачи
# ============================================================
_status_lock = threading.Lock()

# Event, через который UI сообщает "пользователь нажал Стоп".
# Агенты между tool-вызовами не проверяют его (CrewAI не поддерживает
# cooperative cancellation), но мы хотя бы:
#   1) сбрасываем флаг running в UI — задача визуально завершается;
#   2) игнорируем результат, когда тред в конце концов доработает;
#   3) помечаем в истории как "stopped by user".
# Реально убить тред Python не может без грязных хаков (ctypes),
# поэтому фоновой тред доделает текущий tool-вызов и завершится.
_cancel_event = threading.Event()
_current_thread = None
current_task_status = {
    "running": False,
    "progress": "",
    "result": None,
    "error": None,
    "started_at": None,
    "completed_at": None,
    "current_agent": None,
    "session_dir": None,    # Путь к папке артефактов текущего/последнего запуска
    "last_activity": None,  # ISO-время последней записи в лог (для индикатора "живости")
}

# ============================================================
# Кольцевой буфер логов для UI (последние N событий).
# Сюда падает и прогресс от CrewAI, и перехваченный stdout
# (Tool Started, Task Started и т.п. — их CrewAI пишет в консоль).
# ============================================================
import collections
_MAX_LOGS = 500
_logs_buffer = collections.deque(maxlen=_MAX_LOGS)
_logs_lock = threading.Lock()
_log_seq = 0   # монотонный номер, чтобы UI знал, есть ли новые записи

def _append_log(text: str, level: str = "info"):
    """Добавляет запись в кольцевой буфер.
    Заодно обновляет поле last_activity в статусе задачи —
    по нему UI показывает «последняя активность N сек назад».
    """
    global _log_seq
    if not text:
        return
    # Отсекаем мусор от прогресс-бара и слишком длинные строки
    text = text.replace("\r", "").strip()
    if not text or len(text) < 2:
        return
    # Фильтр служебных http-логов uvicorn — они нам не нужны в UI
    if "GET /api/" in text or "POST /api/" in text:
        return
    now_iso = datetime.now().isoformat(timespec="seconds")
    with _logs_lock:
        _log_seq += 1
        _logs_buffer.append({
            "seq": _log_seq,
            "ts": datetime.now().strftime("%H:%M:%S"),
            "text": text[:800],
            "level": level,
        })
    # Обновляем last_activity под своей блокировкой, чтобы не дедлочить logs_lock
    try:
        with _status_lock:
            current_task_status["last_activity"] = now_iso
    except Exception:
        pass

def _get_logs(since_seq: int = 0, limit: int = 200):
    """Возвращает записи с seq > since_seq."""
    with _logs_lock:
        return [x for x in _logs_buffer if x["seq"] > since_seq][-limit:]

def _clear_logs():
    with _logs_lock:
        _logs_buffer.clear()


# ============================================================
# Перехват stdout/stderr в буфер логов.
# CrewAI красиво печатает Tool Started, Task Completed в stdout —
# в UI мы этого не видим. TeeStream копирует всё и в реальный stdout
# (чтобы сохранилось в терминале), и в наш кольцевой буфер.
# Попутно парсит строки вида "Agent: SEO-исследователь" и
# обновляет current_agent, чтобы карточки в UI меняли статус.
# ============================================================
import re as _re

# Regex для ANSI escape-кодов (цвета rich). Без их отрезания в UI мы видим
# мусор вида █[33m|█[0m — именно это показывал твой скриншот.
_ANSI_RE = _re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')
# Regex для строк, которые CrewAI печатает при переключении агента
_AGENT_RE = _re.compile(r'Agent:\s*(SEO-исследователь|Python-разработчик|QA-Автоматизатор)',
                        _re.IGNORECASE)
# Символы декоративных рамок (Unicode box-drawing + пробелы)
_BOX_CHARS = set("│╭╰╮╯─═╞╡║╔╗╚╝▔▁▏▕ \t")

_AGENT_RU_NAME = {
    "seo-исследователь":   "Аналитик",
    "python-разработчик":  "Кодер",
    "qa-автоматизатор":    "Техлид",
}


class _TeeStream:
    def __init__(self, original, is_err=False):
        self._orig = original
        self._is_err = is_err
        self._line_buf = ""

    def write(self, data):
        try:
            self._orig.write(data)
        except Exception:
            pass
        # Разбираем по строкам, чтобы не дробить вывод на кусочки
        self._line_buf += data
        while "\n" in self._line_buf:
            line, self._line_buf = self._line_buf.split("\n", 1)
            self._process_line(line)
        return len(data)

    def _process_line(self, line):
        # 1) Снимаем ANSI-коды (rich использует их для цвета)
        clean = _ANSI_RE.sub("", line).rstrip()
        if not clean:
            return
        # 2) Убираем символы рамок с краёв + пробелы
        stripped = clean.strip()
        while stripped and stripped[0] in _BOX_CHARS:
            stripped = stripped[1:]
        while stripped and stripped[-1] in _BOX_CHARS:
            stripped = stripped[:-1]
        stripped = stripped.strip()
        if not stripped:
            return
        # 3) Отсекаем строки, состоящие ТОЛЬКО из рамок или служебного мусора
        if all(ch in _BOX_CHARS for ch in stripped):
            return
        # Пропускаем http-запросы uvicorn и ЯВНО пустые технические строки
        if "GET /api/" in stripped or "POST /api/" in stripped:
            return

        # 4) Детектируем переключение активного агента и обновляем UI-статус
        m = _AGENT_RE.search(stripped)
        if m:
            role_lower = m.group(1).lower()
            ru_name = _AGENT_RU_NAME.get(role_lower)
            if ru_name:
                _status_update(current_agent=ru_name)

        # 5) Детектируем завершение задачи/крю — в этот момент всех агентов "done"
        if ("Crew Execution Completed" in stripped or
                "Crew Completion" in stripped):
            _status_update(current_agent=None)

        # 5.5) Ловим сетевые отвалы LLM и подменяем на человеко-понятное сообщение.
        # CrewAI через LiteLLM пишет неочевидное "OpenAI API" (хотя у нас Dashscope),
        # пользователь пугается. Плюс после отвала CrewAI автоматически делает retry
        # (max_retries=2), так что это НЕ фатально — надо успокоить пользователя.
        lower = stripped.lower()
        if ("failed to connect to openai api" in lower or
                "connection error" in lower and "llm" in lower or
                "llm call failed" in lower):
            _append_log(
                "⚠ Связь с LLM-сервером на секунду оборвалась. "
                "CrewAI автоматически делает повторную попытку (max_retries=2). "
                "Если это повторится несколько раз — проверь интернет/VPN или квоту модели.",
                level="warn",
            )
            # Не возвращаемся — исходную строку тоже сохраним, вдруг нужна для дебага
        # Ловим event_pairing_mismatch — чисто информационная ошибка CrewAI
        if "event pairing mismatch" in lower:
            return  # прячем её совсем — это внутренний мусор, пугает

        # 6) Кладём в кольцевой буфер
        _append_log(stripped, level="err" if self._is_err else "info")

    def flush(self):
        try:
            self._orig.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._orig, name)

# Активируем Tee один раз при импорте
_orig_stdout = sys.stdout
_orig_stderr = sys.stderr
sys.stdout = _TeeStream(_orig_stdout, is_err=False)
sys.stderr = _TeeStream(_orig_stderr, is_err=True)

def _status_update(**kwargs):
    """Безопасное обновление полей статуса под блокировкой."""
    with _status_lock:
        current_task_status.update(kwargs)

def _status_snapshot() -> dict:
    with _status_lock:
        return dict(current_task_status)

# История выполненных задач
TASK_HISTORY_FILE = os.path.join(BASE_DIR, "task_history.json")

def load_task_history() -> List[dict]:
    if os.path.exists(TASK_HISTORY_FILE):
        try:
            with open(TASK_HISTORY_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return []

def save_task_history(history: List[dict]):
    """Атомарная запись истории (tmp → replace), защищает от повреждения при падении."""
    tmp = TASK_HISTORY_FILE + ".tmp"
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(history, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, TASK_HISTORY_FILE)


# ============================================================
# API ENDPOINTS
# ============================================================

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """Главная страница - веб-интерфейс."""
    history = load_task_history()
    stats = agency_memory.get_stats()
    api_key = load_api_key()
    usage = usage_tracker.get_stats()
    limits = get_usage_settings()
    limit_check = usage_tracker.check_limits(
        daily_request_limit=limits.get("daily_request_limit", 0),
        monthly_token_limit=limits.get("monthly_token_limit", 0),
    )

    # Новая сигнатура starlette/fastapi: (request, name, context).
    # Старый порядок (name, {request: ..., ...}) выбрасывает
    # TypeError: unhashable type: 'dict' в свежих версиях.
    return templates.TemplateResponse(request, "index.html", {
        "history": history[:20],
        "stats": stats,
        "total_runs": agency_memory.memory.get("total_runs", 0),
        "successful_runs": agency_memory.memory.get("successful_runs", 0),
        "api_key_set": bool(api_key),
        "api_key_mask": mask_api_key(api_key),
        # NVIDIA NIM ключ — карточка статуса показывает его при провайдере nvidia_nim.
        "nvidia_api_key_set": bool(load_nvidia_api_key()),
        "nvidia_api_key_mask": mask_nvidia_api_key(load_nvidia_api_key()),
        # OpenRouter ключ — карточка показывает при провайдере openrouter.
        "openrouter_api_key_set": bool(load_openrouter_api_key()),
        "openrouter_api_key_mask": mask_openrouter_api_key(load_openrouter_api_key()),
        "current_model": get_selected_model(),
        # Передаём провайдера в шаблон, чтобы карточка статуса умела показывать
        # "LM Studio" / "NVIDIA NIM" / "OpenRouter" / "API-ключ".
        "current_provider": get_selected_provider(),
        "usage": usage,
        "limits": limit_check,
    })


@app.post("/api/stop")
async def stop_task():
    """Просит текущую задачу остановиться. Работает в любом состоянии:
    - задача бежит → ставит event, UI сразу «Остановлено»
    - задача уже завершилась (но UI ещё не увидел) → просто чистит state
    Никогда не возвращает ошибку — чтобы пользователь получил предсказуемую
    реакцию на клик."""
    with _status_lock:
        was_running = current_task_status.get("running", False)
        _cancel_event.set()
        current_task_status.update({
            "running": False,
            "progress": "Остановлено" if was_running else "Готово",
            "completed_at": current_task_status.get("completed_at") or datetime.now().isoformat(),
            "current_agent": None,
        })
    if was_running:
        _append_log("[СТОП] Пользователь запросил остановку задачи", level="warn")
    return JSONResponse(content={"status": "stopped" if was_running else "already_done",
                                  "was_running": was_running})


@app.get("/api/status")
async def get_status():
    return JSONResponse(content=_status_snapshot())


@app.get("/api/logs")
async def get_logs(since: int = 0, limit: int = 200):
    """Возвращает лог-записи с номером seq > since. UI использует это для live-обновления."""
    logs = _get_logs(since_seq=since, limit=limit)
    with _logs_lock:
        last_seq = _log_seq
    return JSONResponse(content={"logs": logs, "last_seq": last_seq})


@app.post("/api/logs/clear")
async def clear_logs():
    _clear_logs()
    return JSONResponse(content={"status": "cleared"})


@app.get("/api/usage")
async def get_usage():
    """Статистика использования API и лимиты."""
    limits = get_usage_settings()
    return JSONResponse(content={
        "usage": usage_tracker.get_stats(),
        "limits": usage_tracker.check_limits(
            daily_request_limit=limits.get("daily_request_limit", 0),
            monthly_token_limit=limits.get("monthly_token_limit", 0),
        ),
        "settings": limits,
    })


# --------- Настройки (API-ключ и лимиты) ---------

class SettingsRequest(BaseModel):
    api_key: Optional[str] = None  # Dashscope API ключ
    nvidia_api_key: Optional[str] = None  # NVIDIA NIM API ключ
    openrouter_api_key: Optional[str] = None  # OpenRouter API ключ
    daily_request_limit: Optional[int] = None
    monthly_token_limit: Optional[int] = None
    model: Optional[str] = None
    provider: Optional[str] = None
    lm_studio_url: Optional[str] = None
    lm_studio_model: Optional[str] = None
    fallback_enabled: Optional[bool] = None
    fallback_chain: Optional[List[str]] = None
    # Email / SMTP настройки для доставки отчётов
    email_enabled: Optional[bool] = None
    email_smtp_host: Optional[str] = None
    email_smtp_port: Optional[int] = None
    email_use_ssl: Optional[bool] = None
    email_login: Optional[str] = None
    email_password: Optional[str] = None
    email_to: Optional[str] = None


@app.get("/api/settings")
async def api_settings_get():
    key = load_api_key()
    nvidia_key = load_nvidia_api_key()
    or_key = load_openrouter_api_key()
    fb = get_fallback_settings()
    provider = get_selected_provider()
    lm_settings = get_lm_studio_settings()

    return JSONResponse(content={
        "api_key_set": bool(key),
        "api_key_mask": mask_api_key(key),
        "nvidia_api_key_set": bool(nvidia_key),
        "nvidia_api_key_mask": mask_nvidia_api_key(nvidia_key),
        "openrouter_api_key_set": bool(or_key),
        "openrouter_api_key_mask": mask_openrouter_api_key(or_key),
        "limits": get_usage_settings(),
        "model": get_selected_model(),
        "available_models": [
            {"code": code, "name": name} for code, name in AVAILABLE_MODELS
        ],
        "provider": provider,
        "available_providers": [
            {"code": code, "name": name} for code, name in AVAILABLE_PROVIDERS
        ],
        "lm_studio": lm_settings,
        "fallback": fb,
        "email": get_email_settings(),
    })


@app.post("/api/settings")
async def api_settings_post(payload: SettingsRequest):
    """Сохранить настройки. Ключ шифруется перед записью на диск."""
    changes = []
    errors = []

    # Сохранение API-ключа Dashscope
    if payload.api_key is not None:
        key = payload.api_key.strip()
        if key:
            save_api_key(key)
            changes.append("api_key")
        else:
            delete_api_key()
            changes.append("api_key_cleared")

    # Сохранение API-ключа NVIDIA NIM
    if payload.nvidia_api_key is not None:
        nvidia_key = payload.nvidia_api_key.strip()
        if nvidia_key:
            save_nvidia_api_key(nvidia_key)
            changes.append("nvidia_api_key")
        else:
            delete_nvidia_api_key()
            changes.append("nvidia_api_key_cleared")

    # Сохранение API-ключа OpenRouter
    if payload.openrouter_api_key is not None:
        or_key = payload.openrouter_api_key.strip()
        if or_key:
            save_openrouter_api_key(or_key)
            changes.append("openrouter_api_key")
        else:
            delete_openrouter_api_key()
            changes.append("openrouter_api_key_cleared")

    if payload.daily_request_limit is not None or payload.monthly_token_limit is not None:
        current = get_usage_settings()
        save_usage_settings(
            daily_request_limit=(payload.daily_request_limit
                                  if payload.daily_request_limit is not None
                                  else current["daily_request_limit"]),
            monthly_token_limit=(payload.monthly_token_limit
                                  if payload.monthly_token_limit is not None
                                  else current["monthly_token_limit"]),
        )
        changes.append("limits")

    # Сохранение выбранной модели — только если пришёл валидный код из списка.
    if payload.model:
        if save_selected_model(payload.model):
            changes.append("model")
            _append_log(f"[НАСТРОЙКИ] Модель изменена на {payload.model}", level="warn")
        else:
            errors.append(f"Неизвестный код модели: {payload.model}")

    # Сохранение выбора провайдера
    if payload.provider:
        if save_selected_provider(payload.provider):
            changes.append("provider")
            _append_log(f"[НАСТРОЙКИ] Провайдер изменён на {payload.provider}", level="warn")
        else:
            errors.append(f"Неизвестный провайдер: {payload.provider}")

    # Сохранение настроек LM Studio
    if payload.lm_studio_url or payload.lm_studio_model:
        lm_current = get_lm_studio_settings()
        save_lm_studio_settings(
            enabled=True,
            url=payload.lm_studio_url or lm_current.get("url", LM_STUDIO_DEFAULT_URL),
            model=payload.lm_studio_model or lm_current.get("model", ""),
        )
        changes.append("lm_studio")
        _append_log(f"[НАСТРОЙКИ] LM Studio: URL={payload.lm_studio_url}, модель={payload.lm_studio_model}", level="warn")

    # Сохранение настроек fallback (авто-переключение моделей при 403).
    # Приходит либо вся пара (enabled + chain), либо только enabled.
    if payload.fallback_enabled is not None or payload.fallback_chain is not None:
        current_fb = get_fallback_settings()
        new_enabled = (payload.fallback_enabled
                       if payload.fallback_enabled is not None
                       else current_fb["enabled"])
        new_chain = (payload.fallback_chain
                     if payload.fallback_chain is not None
                     else current_fb["chain"])
        if save_fallback_settings(enabled=new_enabled, chain=new_chain):
            changes.append("fallback")
            _append_log(
                f"[НАСТРОЙКИ] Авто-переключение моделей: "
                f"{'включено' if new_enabled else 'выключено'}, "
                f"цепочка: {', '.join(new_chain)}",
                level="warn",
            )
        else:
            errors.append("Не удалось сохранить fallback — пустая цепочка или неизвестные модели")

    # Email / SMTP настройки
    email_fields_present = any(getattr(payload, f) is not None for f in (
        "email_enabled", "email_smtp_host", "email_smtp_port", "email_use_ssl",
        "email_login", "email_password", "email_to"
    ))
    if email_fields_present:
        save_email_settings(
            enabled=payload.email_enabled,
            smtp_host=payload.email_smtp_host,
            smtp_port=payload.email_smtp_port,
            use_ssl=payload.email_use_ssl,
            login=payload.email_login,
            password=payload.email_password,  # None = не трогать, "" = удалить
            to_addr=payload.email_to,
        )
        changes.append("email")
        _append_log("[НАСТРОЙКИ] Email-доставка обновлена.")

    # Сбрасываем кэш фабрики, чтобы новые настройки подхватились на следующем запуске.
    global AgencyFactory
    AgencyFactory = None

    return JSONResponse(content={"status": "ok", "changed": changes, "errors": errors})


# --------- Запуск задачи ---------

class TaskRequest(BaseModel):
    task: str
    context: Optional[str] = ""
    mode: Optional[str] = "simple"
    agents: Optional[List[str]] = []
    # Домен задачи — определяет, в какую подпапку сохранять (Documents/Programs)
    # и какие уроки подгружать в память агентов. Значения: "seo", "code", "general".
    domain: Optional[str] = "general"
    # Если True — перед запуском агентов пробуем распознать скил из текста
    # задачи (parse_prompt). Распознали → запускаем скил напрямую, без LLM.
    # Не распознали → обычный путь через агентов.
    auto_skill: Optional[bool] = True


@app.post("/api/run")
async def run_task(request: TaskRequest):
    """Запустить задачу выполнения агентами."""

    # Атомарная проверка + установка флага под блокировкой.
    with _status_lock:
        if current_task_status["running"]:
            return JSONResponse(
                status_code=400,
                content={"error": "Задача уже выполняется. Дождитесь завершения."}
            )
        current_task_status.update({
            "running": True,
            "progress": "Инициализация...",
            "result": None,
            "error": None,
            "started_at": datetime.now().isoformat(),
            "completed_at": None,
            "current_agent": None,
            "session_dir": None,
        })
        # Сбрасываем флаг отмены от предыдущего запуска
        _cancel_event.clear()

    # Свежие логи: чистим буфер, чтобы UI показал только текущий запуск
    _clear_logs()
    _append_log(f"[СТАРТ] Задача: {request.task[:200]}")

    # ============================================================
    # ПАРСЕР ПРОМПТОВ: попытка распознать скил из текста задачи
    # ============================================================
    # Если auto_skill включён и текст задачи уверенно сопоставляется со скилом
    # (например "проверь битые ссылки на example.com до 500 страниц"), запускаем
    # детерминированный скил напрямую — без LLM, без квот, мгновенно.
    # Скилу не нужен API-ключ, поэтому делаем это ДО проверок ключей.
    if request.auto_skill and SKILLS_AVAILABLE:
        try:
            from skills.prompt_parser import parse_prompt_multi, explain_parse
            chain = parse_prompt_multi(request.task)
        except Exception:
            chain = []

        if chain:
            _append_log(f"[ПАРСЕР] {explain_parse(request.task)}")
            if len(chain) == 1:
                _append_log(f"[ПАРСЕР] Запускаю скил '{chain[0][0]}' напрямую (без LLM).")
            else:
                codes = ", ".join(c for c, _ in chain)
                _append_log(f"[ПАРСЕР] Запускаю цепочку скилов ({codes}) без LLM.")
            _run_skills_chain_in_background(chain, origin_task=request.task)
            return JSONResponse(content={
                "status": "started",
                "mode": "skill",
                "skills": [c for c, _ in chain],
                "message": explain_parse(request.task),
            })
        else:
            # Парсер решил что задача для агентов — пишем почему,
            # чтобы пользователь понимал логику, а не гадал.
            _append_log(f"[ПАРСЕР] {explain_parse(request.task)}")

    # Проверка: задан ли ключ для выбранного провайдера?
    # - Dashscope: требует API-ключ
    # - LM Studio: локальный сервер, ключ не требуется
    # - NVIDIA NIM: требует API-ключ от build.nvidia.com
    current_provider = get_selected_provider()
    if current_provider == "dashscope" and not load_api_key():
        _status_update(running=False, error="API-ключ не задан. Откройте Настройки.",
                       progress="Ошибка", completed_at=datetime.now().isoformat())
        return JSONResponse(status_code=400,
                            content={"error": "API-ключ Dashscope не задан. Либо введите ключ, либо переключитесь на LM Studio/NVIDIA NIM в Настройках."})

    if current_provider == "nvidia_nim" and not load_nvidia_api_key():
        _status_update(running=False, error="API-ключ NVIDIA NIM не задан. Откройте Настройки.",
                       progress="Ошибка", completed_at=datetime.now().isoformat())
        return JSONResponse(status_code=400,
                            content={"error": "API-ключ NVIDIA NIM не задан. Получите ключ на https://build.nvidia.com/settings/api-keys"})

    if current_provider == "openrouter" and not load_openrouter_api_key():
        _status_update(running=False, error="API-ключ OpenRouter не задан. Откройте Настройки.",
                       progress="Ошибка", completed_at=datetime.now().isoformat())
        return JSONResponse(status_code=400,
                            content={"error": "API-ключ OpenRouter не задан. Получите бесплатный ключ на https://openrouter.ai/settings/keys"})

    # Для LM Studio проверяем что сервер вообще доступен
    if current_provider == "lm_studio":
        from lm_studio_config import get_lm_studio_settings, is_lm_studio_available
        lm = get_lm_studio_settings()
        available, err_msg = is_lm_studio_available(lm.get("url", ""))
        if not available:
            full_error = f"LM Studio недоступен. {err_msg}"
            _append_log(f"[LM Studio] {err_msg}", level="err")
            _status_update(running=False, error=full_error,
                           progress="Ошибка", completed_at=datetime.now().isoformat())
            return JSONResponse(status_code=400, content={"error": full_error})

    # Проверка лимитов
    limits_cfg = get_usage_settings()
    limit_check = usage_tracker.check_limits(
        daily_request_limit=limits_cfg.get("daily_request_limit", 0),
        monthly_token_limit=limits_cfg.get("monthly_token_limit", 0),
    )
    if limit_check["daily_exceeded"] or limit_check["monthly_exceeded"]:
        _status_update(running=False,
                       error=f"Превышен лимит: {limit_check}",
                       progress="Лимит", completed_at=datetime.now().isoformat())
        return JSONResponse(status_code=429,
                            content={"error": "Превышен локальный лимит использования.",
                                     "details": limit_check})

    def _record_usage_from_factory(factory, source=None):
        """Извлекает токены и записывает в usage_tracker.
        Зовётся и при успехе (source=CrewOutput), и при ошибке (source=None,
        тогда метрики берутся из factory._last_crew).

        Разные версии crewai хранят метрики в разных полях/местах:
          - CrewOutput.token_usage / .usage_metrics
          - Crew.usage_metrics
        Пробуем все варианты.
        """
        tu = None
        # Сначала пробуем из source (CrewOutput при успехе)
        if source is not None:
            tu = getattr(source, "token_usage", None) or getattr(source, "usage_metrics", None)
        # Если не вышло — пытаемся достать из последнего crew (даже если задача упала)
        if tu is None:
            crew = getattr(factory, "_last_crew", None)
            if crew is not None:
                tu = getattr(crew, "usage_metrics", None) or getattr(crew, "token_usage", None)
        if tu is None:
            return  # ничего не нашли — просто молча выходим

        try:
            prompt_t = getattr(tu, "prompt_tokens", 0) or \
                       (tu.get("prompt_tokens", 0) if isinstance(tu, dict) else 0)
            compl_t = getattr(tu, "completion_tokens", 0) or \
                      (tu.get("completion_tokens", 0) if isinstance(tu, dict) else 0)
            if prompt_t or compl_t:
                usage_tracker.record_call(
                    input_tokens=int(prompt_t or 0),
                    output_tokens=int(compl_t or 0),
                    model=f"dashscope/{getattr(factory, 'model_code', 'qwen-max')}",
                )
                _append_log(f"[УЧЁТ] Токены: {prompt_t} вход / {compl_t} выход")
        except Exception as e:
            _append_log(f"[УЧЁТ] Не удалось извлечь метрики токенов: {e}")

    def execute_task():
        run_success = False
        result_text = ""
        agents_used = []
        session_dir = None   # Путь к папке артефактов текущего запуска
        # Фабрика создаётся внутри try ниже. Если упадёт ДО создания —
        # переменная останется None, и _record_usage_from_factory не зовётся.
        factory = None

        # Нормализуем домен на входе
        domain = request.domain if request.domain in ("seo", "code", "general") else "general"

        try:
            factory = _get_factory(domain=domain)

            def progress_cb(msg, agent_name=None):
                # Если агент не указан явно — пробуем определить по тексту прогресса.
                # CrewAI в process выдаёт сообщения вроде:
                #   "Task started: ... Agent: SEO-исследователь"
                #   "Working Agent: Python-разработчик"
                # а наши собственные сообщения в create_tasks содержат роль напрямую.
                if not agent_name and msg:
                    low = msg.lower()
                    if ("seo-исследователь" in low or "researcher" in low
                            or "аналитик" in low):
                        agent_name = "Аналитик"
                    elif ("python-разработчик" in low or "coder" in low
                          or "кодер" in low):
                        agent_name = "Кодер"
                    elif ("qa-автоматизатор" in low or "critic" in low
                          or "техлид" in low):
                        agent_name = "Техлид"

                kw = {"progress": msg}
                if agent_name:
                    kw["current_agent"] = agent_name
                _status_update(**kw)
                # Дублируем в кольцевой буфер логов (см. ниже)
                _append_log(msg)

            if request.mode == "advanced":
                try:
                    tasks_list = json.loads(request.task)
                except json.JSONDecodeError:
                    raise ValueError("Неверный формат задач для расширенного режима")

                agents_used = request.agents if request.agents else [t.get('agent') for t in tasks_list]
                progress_cb(f"Запуск агентов: {', '.join(agents_used)}...")

                results = []
                for task_item in tasks_list:
                    agent_role = task_item.get('agent', 'analyst')
                    task_desc = task_item.get('task', '')

                    agent_name = {'analyst': 'Аналитик',
                                  'coder': 'Кодер',
                                  'techlead': 'Техлид'}.get(agent_role, agent_role)
                    progress_cb(f"Работает: {agent_name}...", agent_name=agent_name)

                    # run_single_agent теперь возвращает кортеж (result_str, session_dir)
                    result, sess = factory.run_single_agent(
                        agent_role=agent_role,
                        task_description=task_desc,
                        callback=lambda msg, a=agent_name: progress_cb(f"{a}: {msg}", agent_name=a),
                    )
                    # В advanced-режиме каждый вызов создаёт свою session_dir —
                    # но т.к. фабрика одна, они все окажутся в одной папке после
                    # первого вызова (т.к. _create_session_dir сохраняется в self.session_dir).
                    # Запоминаем последнюю.
                    session_dir = sess
                    results.append(f"=== {agent_name} ===\n{result}")

                result_text = "\n\n".join(results)
                progress_cb("Все агенты завершили работу", agent_name=None)

            else:
                progress_cb("Создание агентов...")
                agents_used = ['analyst', 'coder', 'techlead']

                # run() теперь возвращает кортеж (result, session_dir)
                result, session_dir = factory.run(
                    task_description=request.task,
                    additional_context=request.context or "",
                    callback=lambda msg: progress_cb(msg),
                )

                result_text = str(result)

                # Детект пустого Final Answer от слабых моделей.
                # Qwen 7B и подобные иногда выдают результат вида "```" или
                # просто пустую строку с переводами строк. Это значит модель
                # сорвалась — задача формально "выполнена", но на деле ничего
                # не произошло. Помечаем явно, чтобы пользователь не думал
                # что отчёт где-то лежит и просто его не нашёл.
                stripped = result_text.strip().replace("`", "").replace("\n", "").strip()
                if not stripped or len(stripped) < 20:
                    _append_log(
                        "[ВНИМАНИЕ] LLM вернул пустой или мусорный Final Answer "
                        f"({result_text!r}). Возможно модель не справилась с tool-calling. "
                        "Посмотри в папке сессии — реальные артефакты могли сохраниться "
                        "если агенты вызвали file_writer/Save And Run Python Script. "
                        "Если папка пуста — попробуй другую модель (Qwen2.5-14B, "
                        "Llama-3.1-8B-Instruct) или задачу попроще.",
                        level="warn"
                    )
                    if not result_text.strip():
                        result_text = ("[Пустой ответ от LLM]\n\nLLM-модель не выдала Final Answer. "
                                       "Проверь папку сессии — возможно агенты что-то сохранили.")

                progress_cb("Завершено")

                # Извлекаем использованные токены — теперь это helper-функция,
                # которую зовём и при успехе, и при ошибке (см. except ниже),
                # потому что токены тратятся ДО получения ответа.
                _record_usage_from_factory(factory, source=result)

            run_success = True
            _status_update(result=result_text, session_dir=session_dir)

            history = load_task_history()
            history.insert(0, {
                "task": request.task[:200],
                "context": request.context,
                "mode": request.mode,
                "domain": domain,
                "agents": agents_used,
                "success": True,
                "result": result_text[:500],
                "session_dir": session_dir,
                "timestamp": datetime.now().isoformat(),
            })
            save_task_history(history[:100])

            save_run_result(
                success=True,
                insights=[f"Задача выполнена в режиме {request.mode}: {request.task[:100]}..."],
                domain=domain,
            )

        except Exception as e:
            error_text = f"{str(e)}\n\n{traceback.format_exc()}"
            _status_update(error=error_text, progress="Ошибка", session_dir=session_dir)

            # Учитываем токены даже при ошибке — они уже потрачены до падения.
            # factory может быть None если упало ДО её создания (например, нет API-ключа).
            if factory is not None:
                _record_usage_from_factory(factory, source=None)

            history = load_task_history()
            history.insert(0, {
                "task": request.task[:200],
                "context": request.context,
                "mode": request.mode,
                "domain": domain,
                "agents": agents_used if agents_used else [],
                "success": False,
                "error": error_text[:500],
                "session_dir": session_dir,
                "timestamp": datetime.now().isoformat(),
            })
            save_task_history(history[:100])

            # В память пишем только первую строку ошибки (add_lesson делает усечение).
            save_run_result(success=False, errors=[str(e)], domain=domain)

        finally:
            # Если пользователь нажал Стоп — не перезаписываем уже стоящий running=False
            if _cancel_event.is_set():
                _status_update(running=False,
                               progress="Остановлено пользователем",
                               completed_at=datetime.now().isoformat(),
                               current_agent=None)
                _append_log("[СТОП] Задача остановлена")
            else:
                _status_update(running=False,
                               completed_at=datetime.now().isoformat(),
                               current_agent=None)
                _append_log("[ФИНИШ] Задача завершена")

    thread = threading.Thread(target=execute_task, daemon=True)
    global _current_thread
    _current_thread = thread
    thread.start()

    return JSONResponse(content={"status": "started", "message": "Задача запущена"})


@app.get("/api/history")
async def get_history(limit: int = 20):
    history = load_task_history()[:limit]
    return JSONResponse(content=history)


@app.get("/api/memory")
async def get_memory():
    return JSONResponse(content={
        "stats": agency_memory.get_stats(),
        "total_runs": agency_memory.memory.get("total_runs", 0),
        "successful_runs": agency_memory.memory.get("successful_runs", 0),
        "lessons_count": {
            "researcher": len(agency_memory.memory["lessons"]["researcher"]),
            "coder": len(agency_memory.memory["lessons"]["coder"]),
            "critic": len(agency_memory.memory["lessons"]["critic"]),
            "general": len(agency_memory.memory["lessons"]["general"]),
        }
    })


@app.delete("/api/history/clear")
async def clear_history():
    save_task_history([])
    return JSONResponse(content={"status": "cleared"})


# --------- Скачивание созданных отчётов ---------

@app.get("/api/files")
async def list_generated_files():
    """Список файлов из Documents/ и Programs/ — артефакты агентов по сессиям."""
    if not os.path.isdir(WORK_DIR):
        return JSONResponse(content={"files": []})

    allowed_ext = {".docx", ".md", ".txt", ".png", ".jpg", ".jpeg", ".html", ".py", ".json", ".xml", ".csv"}
    files = []

    # Ищем в обеих служебных папках — Documents (SEO/общее) и Programs (код).
    for subroot in ("Documents", "Programs"):
        root_path = os.path.join(WORK_DIR, subroot)
        if not os.path.isdir(root_path):
            continue

        # Рекурсивный обход session-папок внутри.
        for session_name in sorted(os.listdir(root_path), reverse=True):
            session_path = os.path.join(root_path, session_name)
            if not os.path.isdir(session_path):
                continue
            try:
                for fname in sorted(os.listdir(session_path)):
                    fpath = os.path.join(session_path, fname)
                    if not os.path.isfile(fpath):
                        continue
                    if os.path.splitext(fname)[1].lower() not in allowed_ext:
                        continue
                    # Относительный путь от WORK_DIR — им пользуемся как идентификатором
                    rel_path = os.path.relpath(fpath, WORK_DIR).replace("\\", "/")
                    try:
                        files.append({
                            "name": fname,
                            "path": rel_path,
                            "session": f"{subroot}/{session_name}",
                            "size": os.path.getsize(fpath),
                            "modified": datetime.fromtimestamp(os.path.getmtime(fpath)).isoformat(timespec="seconds"),
                        })
                    except OSError:
                        continue
            except OSError:
                continue

    # Сортируем по времени модификации (свежие сверху)
    files.sort(key=lambda x: x["modified"], reverse=True)
    return JSONResponse(content={"files": files[:300]})


@app.get("/api/files/download")
async def download_file(path: str):
    """Скачать файл по относительному пути из WORK_DIR.
    path — например, "Documents/new_Otchet_22_04_2026/report.docx".
    Защищено от path traversal.
    """
    if not path or ".." in path.replace("\\", "/").split("/"):
        return JSONResponse(status_code=400, content={"error": "Недопустимый путь"})

    # Нормализуем разделители под ОС
    rel = path.replace("/", os.sep).replace("\\", os.sep)
    full = os.path.abspath(os.path.join(WORK_DIR, rel))
    work_abs = os.path.abspath(WORK_DIR)
    if not (full == work_abs or full.startswith(work_abs + os.sep)):
        return JSONResponse(status_code=400, content={"error": "Выход за пределы рабочей папки запрещён"})
    if not os.path.isfile(full):
        return JSONResponse(status_code=404, content={"error": "Файл не найден"})

    return FileResponse(full, filename=os.path.basename(full))


# ============================================================
# СКИЛЫ — детерминированные SEO-задачи без LLM
# ============================================================
# Скилы лежат в папке skills/. Каждый скил — Python-класс с методом run().
# Они запускаются прямо из UI (вкладка "Скилы") или могут вызываться
# агентами CrewAI как обычные тулзы (см. agency_core.py).

try:
    from skills import list_skills, get_skill
    SKILLS_AVAILABLE = True
except Exception as _skill_import_err:
    print(f"[ВНИМАНИЕ] Скилы не загрузились: {_skill_import_err}", file=sys.stderr)
    SKILLS_AVAILABLE = False
    list_skills = lambda: []
    get_skill = lambda code: None

# Проверка покрытия скилов парсером промптов.
# Зачем: когда добавляется новый скил, легко забыть прописать для него
# ключевые слова в prompt_parser — и парсер будет молча его игнорировать.
# Ровно эта ошибка была допущена с зашитым списком моделей OpenRouter
# (список устарел за 3 месяца и никто не заметил). Теперь при старте
# сервера в консоль печатается предупреждение.
if SKILLS_AVAILABLE:
    try:
        from skills.prompt_parser import coverage_report as _pp_coverage
        _cov = _pp_coverage()
        if _cov["uncovered"]:
            print(f"[ПАРСЕР] ВНИМАНИЕ: скилы без ключевых слов в prompt_parser.py: "
                  f"{', '.join(_cov['uncovered'])}. "
                  f"Пользователь не сможет вызвать их фразой — только вручную "
                  f"из вкладки «Скилы». Добавьте триггеры в _SKILL_KEYWORDS.",
                  file=sys.stderr)
        if _cov["orphan"]:
            print(f"[ПАРСЕР] ВНИМАНИЕ: в prompt_parser.py есть ключевые слова для "
                  f"несуществующих скилов: {', '.join(_cov['orphan'])}.",
                  file=sys.stderr)
    except Exception as _cov_err:
        print(f"[ПАРСЕР] Не удалось проверить покрытие скилов: {_cov_err}",
              file=sys.stderr)


# ============================================================
# OPENROUTER — динамический список бесплатных моделей
# ============================================================
# Раньше список моделей с префиксом "openrouter/...:free" был жёстко
# прописан в config.py.AVAILABLE_MODELS. Это была ошибка: бесплатные
# модели на OpenRouter постоянно меняются — провайдеры дают их как
# временное промо и убирают через недели/месяцы. Список устаревал.
#
# Теперь список подгружается с openrouter.ai/api/v1/models при открытии
# Настроек. Эндпоинт публичный, ключ не требуется. Кэш на 1 час
# в памяти процесса — чтобы не дёргать OpenRouter каждый раз.

# {ts: <unix_timestamp>, "data": [{"id":..., "name":..., "tools": bool, "context": int}, ...]}
_openrouter_models_cache = {"ts": 0, "data": None}
_OPENROUTER_CACHE_TTL = 3600  # 1 час


def _fetch_openrouter_free_models():
    """
    Скачивает с OpenRouter список моделей и возвращает только бесплатные
    (pricing.prompt == "0" AND pricing.completion == "0"), отсортированные
    по имени. Возвращает None при ошибке сети — UI должен это обработать.
    """
    import requests as _requests
    import time as _time

    # Проверяем кэш
    now = _time.time()
    if (_openrouter_models_cache["data"] is not None
            and (now - _openrouter_models_cache["ts"]) < _OPENROUTER_CACHE_TTL):
        return _openrouter_models_cache["data"]

    try:
        resp = _requests.get(
            "https://openrouter.ai/api/v1/models",
            timeout=15,
            headers={"User-Agent": "Agenty-SEO/1.7.21"},
        )
        if resp.status_code != 200:
            return None
        body = resp.json()
    except Exception as e:
        print(f"[OpenRouter] Не удалось получить список моделей: {e}", file=sys.stderr)
        return None

    models = body.get("data") or []
    free = []
    for m in models:
        try:
            pricing = m.get("pricing") or {}
            prompt_price = str(pricing.get("prompt", "")).strip()
            completion_price = str(pricing.get("completion", "")).strip()
            # Бесплатно — обе цены "0" или "0.0" или подобное.
            if prompt_price not in ("0", "0.0", "") or completion_price not in ("0", "0.0", ""):
                continue

            mid = m.get("id", "").strip()
            if not mid:
                continue

            supported = m.get("supported_parameters") or []
            has_tools = "tools" in supported

            # Output modalities — отсеиваем чисто image/audio/video модели
            # (они не подходят для агентских задач CrewAI с текстовым выводом)
            arch = m.get("architecture") or {}
            out_mods = arch.get("output_modalities") or ["text"]
            if "text" not in out_mods:
                continue

            free.append({
                "id": mid,
                "name": m.get("name") or mid,
                "tools": has_tools,
                "context": m.get("context_length") or 0,
                "description": (m.get("description") or "")[:200],
            })
        except Exception:
            continue

    # Сортировка: tool-capable сначала, потом по имени
    free.sort(key=lambda x: (not x["tools"], x["name"].lower()))

    _openrouter_models_cache["ts"] = now
    _openrouter_models_cache["data"] = free
    return free


@app.get("/api/openrouter/free-models")
async def api_openrouter_free_models():
    """Возвращает актуальный список бесплатных моделей OpenRouter.

    UI вызывает при открытии Настроек когда выбран провайдер openrouter.
    При сетевой ошибке возвращает 503 — UI покажет сообщение и оставит
    дропдаун пустым (можно ввести модель вручную в текстовое поле).
    """
    data = _fetch_openrouter_free_models()
    if data is None:
        return JSONResponse(
            status_code=503,
            content={
                "error": "Не удалось получить список моделей с OpenRouter. "
                         "Проверь интернет или введи модель вручную в поле ниже.",
                "models": [],
            }
        )
    return JSONResponse(content={
        "models": data,
        "count": len(data),
        "cached_at": _openrouter_models_cache["ts"],
    })


@app.post("/api/email/test")
async def api_email_test():
    """
    Пробная отправка письма на текущие настройки.

    Зачем: без этого пользователь узнаёт что пароль SMTP неверный только
    после первого реального аудита — то есть через 10 минут работы скила.
    Кнопка «Проверить отправку» в Настройках даёт ответ за 3 секунды.
    """
    try:
        from config import get_email_settings, load_email_password
        from email_sender import send_report_email
    except Exception as e:
        return JSONResponse(status_code=500,
                            content={"ok": False, "error": f"Модуль email недоступен: {e}"})

    cfg = get_email_settings()
    if not cfg.get("login"):
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "Не задан email-логин. Сохраните настройки."})
    if not cfg.get("to_addr"):
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "Не задан получатель. Сохраните настройки."})

    password = load_email_password()
    if not password:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "Не задан пароль SMTP. Введите его и сохраните настройки."})

    result = send_report_email(
        smtp_host=cfg["smtp_host"],
        smtp_port=cfg["smtp_port"],
        use_ssl=cfg["use_ssl"],
        login=cfg["login"],
        password=password,
        to_addr=cfg["to_addr"],
        subject="Agenty: проверка отправки",
        body=("Это тестовое письмо от Agenty SEO.\n\n"
              "Если вы его получили — настройки SMTP работают, отчёты будут "
              "приходить автоматически после завершения скилов.\n\n"
              f"Сервер: {cfg['smtp_host']}:{cfg['smtp_port']} "
              f"({'SSL' if cfg['use_ssl'] else 'STARTTLS'})\n"),
        attachments=None,
        timeout=20,
    )
    if result["success"]:
        _append_log(f"[EMAIL] Тестовое письмо отправлено на {cfg['to_addr']}.")
        return JSONResponse(content={"ok": True,
                                     "message": f"Письмо отправлено на {cfg['to_addr']}. Проверьте почту."})
    _append_log(f"[EMAIL] Тест не прошёл: {result['error']}", level="err")
    return JSONResponse(status_code=400, content={"ok": False, "error": result["error"]})


@app.get("/api/skills")
async def api_skills_list():
    """Список доступных скилов с описанием параметров для UI."""
    if not SKILLS_AVAILABLE:
        return JSONResponse(
            status_code=503,
            content={"error": "Подсистема скилов не загрузилась. Проверь install_deps.bat."}
        )
    return JSONResponse(content={"skills": list_skills()})


class SkillRunRequest(BaseModel):
    code: str
    params: dict = {}


def _send_report_email_if_enabled(skill_name: str, summary: str,
                                  output_path: str, origin_task: str = "",
                                  success: bool = True,
                                  extra_attachments: list = None):
    """
    Если в настройках включена email-доставка — отправляет отчёт на почту.

    Вызывается после завершения скила (успешного ИЛИ упавшего).
    Почему при ошибке тоже: для автозапуска по расписанию (v1.7.25) молчание
    неотличимо от успеха. Если ночной аудит сломался — нужно узнать письмом,
    а не обнаружить через неделю что отчётов нет.

    Все ошибки логируются, но не роняют основной поток (email — необязательная
    фича, её отказ не должен убивать результат скила).

    Args:
        skill_name: человекочитаемое имя скила
        summary: итоговая строка результата (или текст ошибки)
        output_path: путь к основному файлу отчёта ("" если нет)
        origin_task: исходный текст задачи пользователя
        success: True = успех, False = скил упал (меняет тему письма)
        extra_attachments: дополнительные файлы (для цепочки скилов)
    """
    try:
        from config import get_email_settings, load_email_password
        from email_sender import send_report_email
    except Exception:
        return

    email_cfg = get_email_settings()
    if not email_cfg.get("enabled"):
        return
    if not email_cfg.get("to_addr") or not email_cfg.get("login"):
        _append_log("[EMAIL] Доставка включена, но не задан login или получатель — пропускаю.")
        return

    password = load_email_password()
    if not password:
        _append_log("[EMAIL] Доставка включена, но не задан пароль SMTP — пропускаю.")
        return

    # Собираем список вложений
    attachments = []
    if output_path:
        attachments.append(output_path)
    if extra_attachments:
        attachments.extend([p for p in extra_attachments if p and p != output_path])

    # ── Проверка размера вложений ──
    # Yandex/Gmail отклоняют письма больше ~25 МБ. Excel на 2000 страниц
    # может это превысить. Лучше отправить письмо БЕЗ вложения с указанием
    # локального пути, чем получить SMTP-отказ и остаться совсем без письма.
    MAX_ATTACH_BYTES = 20 * 1024 * 1024  # 20 МБ с запасом
    kept, skipped = [], []
    total = 0
    for path in attachments:
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if total + size > MAX_ATTACH_BYTES:
            skipped.append((path, size))
        else:
            kept.append(path)
            total += size

    status_word = "готов" if success else "ОШИБКА"
    subject = f"Agenty: {status_word} — «{skill_name}»"

    body_lines = [
        "Автоматический отчёт от Agenty SEO.",
        "",
        f"Задача: {origin_task or skill_name}",
        f"Скил: {skill_name}",
        f"Статус: {'успешно завершён' if success else 'ЗАВЕРШИЛСЯ С ОШИБКОЙ'}",
        "",
        "Результат:",
        summary,
        "",
    ]
    if kept:
        body_lines.append(f"Приложено файлов: {len(kept)} ({total // 1024} КБ).")
    if skipped:
        body_lines.append("")
        body_lines.append("Не приложены (слишком большие для письма) —")
        body_lines.append("файлы лежат локально:")
        for path, size in skipped:
            body_lines.append(f"  • {path} ({size // (1024 * 1024)} МБ)")
    if not kept and not skipped:
        body_lines.append("Файл отчёта не создан.")

    _append_log(f"[EMAIL] Отправляю на {email_cfg['to_addr']}"
                f"{f' ({len(kept)} вложений)' if kept else ' (без вложений)'}...")

    result = send_report_email(
        smtp_host=email_cfg["smtp_host"],
        smtp_port=email_cfg["smtp_port"],
        use_ssl=email_cfg["use_ssl"],
        login=email_cfg["login"],
        password=password,
        to_addr=email_cfg["to_addr"],
        subject=subject,
        body="\n".join(body_lines),
        attachments=kept,
    )
    if result["success"]:
        _append_log(f"[EMAIL] Отправлено ({result['attached']} вложений).")
    else:
        _append_log(f"[EMAIL] Не удалось отправить: {result['error']}", level="err")


def _run_skill_in_background(skill_code: str, raw_params: dict, origin_task: str = ""):
    """
    Запускает ОДИН скил в фоне. Обёртка над _run_skills_chain_in_background.
    Оставлена для обратной совместимости (/api/skill/run).
    """
    _run_skills_chain_in_background([(skill_code, raw_params)], origin_task)


def _run_skills_chain_in_background(chain: list, origin_task: str = ""):
    """
    Запускает ЦЕПОЧКУ скилов последовательно в одном фоновом потоке.

    Зачем цепочка: промпт "проверь и битые ссылки и alt теги на example.com"
    содержит два запроса. Первая версия парсера выбирала один и молча теряла
    второй. Теперь выполняются оба, а отчёты уходят ОДНИМ письмом.

    Args:
        chain: [(skill_code, raw_params), ...] — порядок соблюдается
        origin_task: исходный текст задачи пользователя

    Общая логика для:
      - /api/skill/run (явный запуск скила из вкладки "Скилы")
      - /api/run с распознанной парсером цепочкой
      - шедулера (v1.7.25)
    """
    import threading

    # Валидируем всю цепочку ДО запуска потока — чтобы ошибку параметров
    # можно было вернуть сразу, а не обнаружить на третьем скиле из трёх.
    prepared = []
    for skill_code, raw_params in chain:
        skill = get_skill(skill_code)
        if skill is None:
            _append_log(f"[СКИЛ] Ошибка: скил '{skill_code}' не найден.", level="err")
            return
        try:
            params = skill.validate_params(raw_params)
        except ValueError as e:
            _append_log(f"[СКИЛ] Ошибка параметров ({skill_code}): {e}", level="err")
            _status_update(running=False, progress="Ошибка",
                           completed_at=datetime.now().isoformat(), error=str(e))
            return
        prepared.append((skill, params))

    def worker():
        total = len(prepared)
        if total > 1:
            names = " → ".join(s.name for s, _ in prepared)
            _append_log(f"[ЦЕПОЧКА] {total} скилов: {names}")

        _status_update(running=True,
                       agents_status={"analyst": "Работает...", "coder": "—", "techlead": "—"},
                       progress="Выполняется...",
                       started_at=datetime.now().isoformat(),
                       error=None, completed_at=None)

        all_outputs = []      # пути к созданным файлам (для одного письма)
        all_summaries = []    # тексты результатов
        failures = []         # (имя скила, текст ошибки)

        for idx, (skill, params) in enumerate(prepared, 1):
            prefix = f"[{idx}/{total}] " if total > 1 else ""
            _append_log(f"[СКИЛ] {prefix}Старт: {skill.name}")
            if total > 1:
                _status_update(progress=f"Скил {idx} из {total}: {skill.name}")
            try:
                result = skill.run(params, on_log=lambda msg: _append_log(msg))
                if result.success:
                    _append_log(f"[СКИЛ] {prefix}Готово: {result.summary}")
                    if result.output_path:
                        _append_log(f"[СКИЛ] Файл: {result.output_path}")
                        all_outputs.append(result.output_path)
                    all_summaries.append(f"● {skill.name}\n{result.summary}")

                    history = load_task_history()
                    history.insert(0, {
                        "task": (origin_task or f"[СКИЛ] {skill.name}") + ": " + (
                            params.get("start_url") or params.get("sitemap_url", "")
                        ),
                        "context": "",
                        "mode": "skill",
                        "domain": "seo",
                        "agents": ["skill:" + skill.code],
                        "success": True,
                        "result": result.summary,
                        "session_dir": result.output_path or "",
                        "timestamp": datetime.now().isoformat(),
                    })
                    save_task_history(history[:100])
                else:
                    _append_log(f"[СКИЛ] {prefix}Ошибка: {result.summary}", level="err")
                    failures.append((skill.name, result.summary))
                    all_summaries.append(f"● {skill.name} — ОШИБКА\n{result.summary}")
            except Exception as e:
                import traceback
                err_text = f"{type(e).__name__}: {e}"
                _append_log(f"[СКИЛ] {prefix}Критическая ошибка: {err_text}", level="err")
                _append_log(traceback.format_exc(), level="err")
                failures.append((skill.name, err_text))
                all_summaries.append(f"● {skill.name} — КРИТИЧЕСКАЯ ОШИБКА\n{err_text}")
                # Цепочку не прерываем: остальные скилы независимы,
                # падение одного не должно лишать пользователя других отчётов.

        # ── Итог по всей цепочке ──
        overall_success = len(failures) == 0
        combined_summary = "\n\n".join(all_summaries) if all_summaries else "Нет результатов."
        chain_name = (prepared[0][0].name if total == 1
                      else f"цепочка из {total} скилов")

        # Email — один раз по итогу всей цепочки, со всеми вложениями.
        # Отправляется и при ошибке тоже (для автозапуска молчание = потеря).
        _send_report_email_if_enabled(
            chain_name,
            combined_summary,
            all_outputs[0] if all_outputs else "",
            origin_task,
            success=overall_success,
            extra_attachments=all_outputs[1:] if len(all_outputs) > 1 else None,
        )

        if overall_success:
            _status_update(
                running=False,
                agents_status={"analyst": "Готово ✓", "coder": "—", "techlead": "—"},
                progress="Готово",
                completed_at=datetime.now().isoformat(),
                error=None,
            )
        else:
            err_summary = "; ".join(f"{n}: {e}" for n, e in failures)
            _status_update(
                running=False,
                agents_status={"analyst": "Ошибка", "coder": "—", "techlead": "—"},
                progress="Ошибка" if len(failures) == total else "Частично готово",
                completed_at=datetime.now().isoformat(),
                error=err_summary,
            )

    threading.Thread(target=worker, daemon=True).start()


@app.post("/api/skill/run")
async def api_skill_run(request: SkillRunRequest):
    """
    Запускает скил в фоне. Скилы работают быстро (минуты, не часы).
    Прогресс пишется в общий лог через _append_log, как у задач агентов.
    """
    if not SKILLS_AVAILABLE:
        return JSONResponse(
            status_code=503,
            content={"error": "Скилы недоступны."}
        )

    if current_task_status["running"]:
        return JSONResponse(
            status_code=409,
            content={"error": "Уже идёт другая задача. Дождитесь завершения или нажмите Стоп."}
        )

    skill = get_skill(request.code)
    if skill is None:
        return JSONResponse(
            status_code=404,
            content={"error": f"Скил '{request.code}' не найден."}
        )

    # Валидация параметров до запуска — чтобы вернуть 400 синхронно
    try:
        skill.validate_params(request.params)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})

    _clear_logs()
    _run_skill_in_background(request.code, request.params)
    return JSONResponse(content={"status": "started", "skill": skill.code})


# ============================================================
# ЗАПУСК СЕРВЕРА
# ============================================================

if __name__ == "__main__":
    import uvicorn
    import webbrowser
    import time
    import socket

    print("\n" + "="*50)
    print("  AGENTY — WEB INTERFACE  (v1.7)")
    print("="*50)
    print("  Запуск сервера на http://127.0.0.1:8000")
    print("="*50 + "\n")

    # Предварительная проверка порта 8000. Если занят — сообщаем понятно
    # и предлагаем закрыть конкурирующий процесс. Иначе uvicorn даёт лог
    # "address already in use", но возвращает 0 — пользователь думает что всё хорошо.
    _probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _probe.bind(("127.0.0.1", 8000))
        _probe.close()
    except OSError as _port_err:
        print("[ОШИБКА] Порт 8000 уже занят другим процессом.", file=sys.stderr)
        print(f"  ({_port_err})", file=sys.stderr)
        print("\nЧто делать:", file=sys.stderr)
        print("  1. Закройте предыдущий запуск Agenty (другое окно cmd с этим скриптом).", file=sys.stderr)
        print("  2. Если запуска нет, найдите процесс через cmd:", file=sys.stderr)
        print("        netstat -ano | findstr :8000", file=sys.stderr)
        print("     и прибейте по PID:", file=sys.stderr)
        print("        taskkill /F /PID <pid>", file=sys.stderr)
        try:
            with open("startup_error.log", "w", encoding="utf-8") as _f:
                _f.write(f"Port 8000 already in use: {_port_err}\n")
        except Exception:
            pass
        sys.exit(1)

    def open_browser():
        time.sleep(2)
        webbrowser.open("http://127.0.0.1:8000")

    threading.Thread(target=open_browser, daemon=True).start()

    # Запуск uvicorn — оборачиваем в try/except, чтобы любая стартовая ошибка
    # (сломанный шаблон, отсутствие файла, и т.п.) была записана
    # в файл startup_error.log. Иначе при запуске через двойной клик по
    # Start_Web.bat окно cmd закрывается мгновенно, и пользователь не видит,
    # что именно пошло не так.
    try:
        # ВАЖНО: host=127.0.0.1, НЕ 0.0.0.0 — сервер доступен только с этого компьютера.
        # Это критично в корпоративной сети (см. рекомендации аудита безопасности).
        uvicorn.run(app, host="127.0.0.1", port=8000, reload=False)
    except Exception as _startup_exc:
        import traceback as _tb
        _err_text = (
            f"=== STARTUP ERROR @ {datetime.now().isoformat()} ===\n"
            f"{type(_startup_exc).__name__}: {_startup_exc}\n\n"
            f"{_tb.format_exc()}\n"
        )
        # В консоль — пользователь сможет прочитать (если bat не закрылся сразу)
        print(_err_text, file=sys.stderr)
        # И в файл — на случай если консоль закрылась
        try:
            with open("startup_error.log", "w", encoding="utf-8") as _f:
                _f.write(_err_text)
        except Exception:
            pass
        # Возвращаем ненулевой код выхода, чтобы Start_Web.bat показал предупреждение
        sys.exit(1)
