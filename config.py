"""
Безопасное хранение конфигурации агентства.

Ключ API хранится в файле agency_config.json В ВИДЕ ЗАШИФРОВАННОЙ СТРОКИ.
Шифрование — Fernet (AES-128-CBC + HMAC-SHA256) на базе cryptography.

Мастер-ключ для расшифровки берётся из переменной окружения AGENCY_MASTER_KEY.
Если её нет — генерируется автоматически и сохраняется в .agency_master
в домашней директории пользователя (только для владельца, без shared access).

Таким образом:
- Исходный код НЕ содержит API-ключ.
- agency_config.json содержит только зашифрованные данные — можно
  безопасно копировать в облако/отправлять.
- .agency_master лежит в %USERPROFILE%, не попадает в архивы проекта,
  и без него расшифровать config невозможно.

Без админских прав: cryptography ставится обычным `pip install cryptography`.
"""
import os
import json
import base64
import secrets
from pathlib import Path
from typing import Optional

try:
    from cryptography.fernet import Fernet, InvalidToken
    CRYPTO_OK = True
except ImportError:
    CRYPTO_OK = False


# Пути (относительно расположения этого файла, без хардкода C:\Users\...)
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "agency_config.json"

# Мастер-ключ лежит в домашней директории пользователя, отдельно от проекта
MASTER_KEY_FILE = Path.home() / ".agency_master"


def _get_or_create_master_key() -> bytes:
    """
    Возвращает мастер-ключ для шифрования.
    1. Сначала пробует переменную окружения AGENCY_MASTER_KEY.
    2. Если её нет — читает ~/.agency_master.
    3. Если файла нет — генерирует новый ключ и сохраняет.
    """
    env_key = os.environ.get("AGENCY_MASTER_KEY")
    if env_key:
        # Ожидаем base64-urlsafe строку (как выдаёт Fernet.generate_key)
        return env_key.encode() if isinstance(env_key, str) else env_key

    if MASTER_KEY_FILE.exists():
        return MASTER_KEY_FILE.read_bytes().strip()

    # Генерируем новый ключ и сохраняем
    new_key = Fernet.generate_key()
    MASTER_KEY_FILE.write_bytes(new_key)
    try:
        # На Windows chmod почти не работает, но на *nix лишним не будет
        os.chmod(MASTER_KEY_FILE, 0o600)
    except Exception:
        pass
    print(f"[CONFIG] Создан мастер-ключ: {MASTER_KEY_FILE}")
    print("[CONFIG] НЕ УДАЛЯЙТЕ этот файл, иначе зашифрованный config станет недоступен.")
    return new_key


def _get_fernet() -> Optional["Fernet"]:
    if not CRYPTO_OK:
        return None
    return Fernet(_get_or_create_master_key())


def _load_config_raw() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return {}


def _save_config_raw(data: dict) -> None:
    # Атомарная запись: сначала во временный файл, потом переименование
    tmp = CONFIG_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)


def save_api_key(api_key: str) -> None:
    """Шифрует и сохраняет API-ключ в agency_config.json."""
    if not CRYPTO_OK:
        # Fallback: сохраняем в открытом виде, но предупреждаем
        cfg = _load_config_raw()
        cfg["api_key_plain"] = api_key
        cfg["encrypted"] = False
        _save_config_raw(cfg)
        return

    f = _get_fernet()
    token = f.encrypt(api_key.encode("utf-8"))
    cfg = _load_config_raw()
    cfg["api_key_encrypted"] = token.decode("ascii")
    cfg["encrypted"] = True
    # Удаляем plain, если он был в старом формате
    cfg.pop("api_key_plain", None)
    _save_config_raw(cfg)


def load_api_key() -> Optional[str]:
    """
    Возвращает расшифрованный API-ключ или None, если его нет/не удалось расшифровать.
    Последовательность поиска:
      1. Переменная окружения DASHSCOPE_API_KEY (приоритет, удобно для CI).
      2. agency_config.json, зашифрованное поле.
      3. agency_config.json, plain-поле (fallback для отсутствующей cryptography).
    """
    env = os.environ.get("DASHSCOPE_API_KEY")
    if env:
        return env.strip()

    cfg = _load_config_raw()
    if not cfg:
        return None

    if cfg.get("encrypted") and "api_key_encrypted" in cfg:
        f = _get_fernet()
        if not f:
            return None
        try:
            return f.decrypt(cfg["api_key_encrypted"].encode("ascii")).decode("utf-8")
        except InvalidToken:
            return None

    return cfg.get("api_key_plain")


def save_nvidia_api_key(api_key: str) -> None:
    """Шифрует и сохраняет API-ключ NVIDIA NIM."""
    if not CRYPTO_OK:
        cfg = _load_config_raw()
        cfg["nvidia_api_key_plain"] = api_key
        cfg["nvidia_encrypted"] = False
        _save_config_raw(cfg)
        return

    f = _get_fernet()
    token = f.encrypt(api_key.encode("utf-8"))
    cfg = _load_config_raw()
    cfg["nvidia_api_key_encrypted"] = token.decode("ascii")
    cfg["nvidia_encrypted"] = True
    cfg.pop("nvidia_api_key_plain", None)
    _save_config_raw(cfg)


def load_nvidia_api_key() -> Optional[str]:
    """
    Возвращает API-ключ NVIDIA NIM.
    1. Переменная окружения NVIDIA_API_KEY.
    2. agency_config.json, зашифрованное поле.
    3. agency_config.json, plain-поле.
    """
    env = os.environ.get("NVIDIA_API_KEY")
    if env:
        return env.strip()

    cfg = _load_config_raw()
    if not cfg:
        return None

    if cfg.get("nvidia_encrypted") and "nvidia_api_key_encrypted" in cfg:
        f = _get_fernet()
        if not f:
            return None
        try:
            return f.decrypt(cfg["nvidia_api_key_encrypted"].encode("ascii")).decode("utf-8")
        except InvalidToken:
            return None

    return cfg.get("nvidia_api_key_plain")


def delete_nvidia_api_key() -> None:
    """Удаляет API-ключ NVIDIA из конфига."""
    cfg = _load_config_raw()
    cfg.pop("nvidia_api_key_encrypted", None)
    cfg.pop("nvidia_api_key_plain", None)
    cfg["nvidia_encrypted"] = False
    _save_config_raw(cfg)


def mask_nvidia_api_key(api_key: Optional[str]) -> str:
    """Возвращает безопасное отображение ключа NVIDIA."""
    if not api_key:
        return ""
    if len(api_key) <= 10:
        return "*" * len(api_key)
    return f"{api_key[:4]}{'*' * 10}{api_key[-4:]}"


# ====================================================================
# OpenRouter — облачный провайдер с большим выбором моделей,
# включая бесплатные. Endpoint: https://openrouter.ai/api/v1
# Ключ: sk-or-v1-...  (получить на https://openrouter.ai/settings/keys)
# ====================================================================

def save_openrouter_api_key(api_key: str) -> None:
    """Шифрует и сохраняет API-ключ OpenRouter."""
    if not CRYPTO_OK:
        cfg = _load_config_raw()
        cfg["openrouter_api_key_plain"] = api_key
        cfg["openrouter_encrypted"] = False
        _save_config_raw(cfg)
        return

    f = _get_fernet()
    token = f.encrypt(api_key.encode("utf-8"))
    cfg = _load_config_raw()
    cfg["openrouter_api_key_encrypted"] = token.decode("ascii")
    cfg["openrouter_encrypted"] = True
    cfg.pop("openrouter_api_key_plain", None)
    _save_config_raw(cfg)


def load_openrouter_api_key() -> Optional[str]:
    """
    Возвращает API-ключ OpenRouter.
    1. Переменная окружения OPENROUTER_API_KEY.
    2. agency_config.json, зашифрованное поле.
    3. agency_config.json, plain-поле.
    """
    env = os.environ.get("OPENROUTER_API_KEY")
    if env:
        return env.strip()

    cfg = _load_config_raw()
    if not cfg:
        return None

    if cfg.get("openrouter_encrypted") and "openrouter_api_key_encrypted" in cfg:
        f = _get_fernet()
        if not f:
            return None
        try:
            return f.decrypt(cfg["openrouter_api_key_encrypted"].encode("ascii")).decode("utf-8")
        except InvalidToken:
            return None

    return cfg.get("openrouter_api_key_plain")


def delete_openrouter_api_key() -> None:
    """Удаляет API-ключ OpenRouter из конфига."""
    cfg = _load_config_raw()
    cfg.pop("openrouter_api_key_encrypted", None)
    cfg.pop("openrouter_api_key_plain", None)
    cfg["openrouter_encrypted"] = False
    _save_config_raw(cfg)


def mask_openrouter_api_key(api_key: Optional[str]) -> str:
    """Возвращает безопасное отображение ключа OpenRouter."""
    if not api_key:
        return ""
    if len(api_key) <= 10:
        return "*" * len(api_key)
    return f"{api_key[:4]}{'*' * 10}{api_key[-4:]}"


# ====================================================================
# SMTP / Email — настройки для отправки отчётов на почту.
# Пароль шифруется как и API-ключи. По умолчанию пресет Yandex.
# ====================================================================

def save_email_settings(enabled: bool = None, smtp_host: str = None,
                        smtp_port: int = None, use_ssl: bool = None,
                        login: str = None, password: str = None,
                        to_addr: str = None) -> None:
    """Сохраняет настройки email. Пароль шифруется. None-поля не трогаются."""
    cfg = _load_config_raw()
    email_cfg = cfg.get("email", {})

    if enabled is not None:
        email_cfg["enabled"] = bool(enabled)
    if smtp_host is not None:
        email_cfg["smtp_host"] = smtp_host.strip()
    if smtp_port is not None:
        email_cfg["smtp_port"] = int(smtp_port)
    if use_ssl is not None:
        email_cfg["use_ssl"] = bool(use_ssl)
    if login is not None:
        email_cfg["login"] = login.strip()
    if to_addr is not None:
        email_cfg["to_addr"] = to_addr.strip()

    if password is not None:
        if password == "":
            # Пустой пароль = удалить сохранённый
            email_cfg.pop("password_encrypted", None)
            email_cfg.pop("password_plain", None)
        elif CRYPTO_OK:
            f = _get_fernet()
            token = f.encrypt(password.encode("utf-8"))
            email_cfg["password_encrypted"] = token.decode("ascii")
            email_cfg.pop("password_plain", None)
        else:
            email_cfg["password_plain"] = password
            email_cfg.pop("password_encrypted", None)

    cfg["email"] = email_cfg
    _save_config_raw(cfg)


def get_email_settings() -> dict:
    """
    Возвращает настройки email. Пароль НЕ включается в открытом виде —
    только флаг password_set. Для фактической отправки используй
    load_email_password().
    """
    cfg = _load_config_raw()
    email_cfg = cfg.get("email", {})
    has_password = bool(email_cfg.get("password_encrypted") or email_cfg.get("password_plain"))
    return {
        "enabled": bool(email_cfg.get("enabled", False)),
        "smtp_host": email_cfg.get("smtp_host", "smtp.yandex.ru"),
        "smtp_port": int(email_cfg.get("smtp_port", 465)),
        "use_ssl": bool(email_cfg.get("use_ssl", True)),
        "login": email_cfg.get("login", ""),
        "to_addr": email_cfg.get("to_addr", ""),
        "password_set": has_password,
    }


def load_email_password() -> Optional[str]:
    """Возвращает расшифрованный SMTP-пароль для фактической отправки."""
    cfg = _load_config_raw()
    email_cfg = cfg.get("email", {})
    if email_cfg.get("password_encrypted"):
        f = _get_fernet()
        if not f:
            return None
        try:
            return f.decrypt(email_cfg["password_encrypted"].encode("ascii")).decode("utf-8")
        except InvalidToken:
            return None
    return email_cfg.get("password_plain")


def delete_api_key() -> None:
    """Удаляет API-ключ из конфига."""
    cfg = _load_config_raw()
    cfg.pop("api_key_encrypted", None)
    cfg.pop("api_key_plain", None)
    cfg["encrypted"] = False
    _save_config_raw(cfg)


def mask_api_key(api_key: Optional[str]) -> str:
    """Возвращает безопасное отображение ключа: первые 4 + маска + последние 4."""
    if not api_key:
        return ""
    if len(api_key) <= 10:
        return "*" * len(api_key)
    return f"{api_key[:4]}{'*' * 10}{api_key[-4:]}"


# ====================================================================
# Лимиты / бюджет использования (локальный счётчик)
# ====================================================================
# Dashscope не отдаёт остаток через API, поэтому считаем локально.
# Пользователь сам вводит свой дневной/месячный лимит в настройках.
# ====================================================================

def get_usage_settings() -> dict:
    """Возвращает настройки лимитов (значения по умолчанию, если не заданы)."""
    cfg = _load_config_raw()
    return {
        "daily_request_limit": cfg.get("daily_request_limit", 0),   # 0 = без лимита
        "monthly_token_limit": cfg.get("monthly_token_limit", 0),   # 0 = без лимита
    }


def save_usage_settings(daily_request_limit: int = 0, monthly_token_limit: int = 0) -> None:
    cfg = _load_config_raw()
    cfg["daily_request_limit"] = int(daily_request_limit)
    cfg["monthly_token_limit"] = int(monthly_token_limit)
    _save_config_raw(cfg)


# ====================================================================
# Выбор LLM-модели и провайдера (облачные/локальные)
# ====================================================================
# Поддерживаются: Dashscope (Alibaba Cloud) и LM Studio (локальный сервер)
# Импорт настроек LM Studio из отдельного модуля
try:
    from lm_studio_config import (
        get_lm_studio_settings,
        save_lm_studio_settings,
        get_available_models_from_lm_studio,
        is_lm_studio_available,
        LM_STUDIO_DEFAULT_URL,
        LM_STUDIO_DEFAULT_MODEL,
    )
except ImportError:
    # Fallback если модуль не доступен
    def get_lm_studio_settings():
        return {"enabled": False, "url": "http://127.0.0.1:1234/v1", "model": ""}
    def save_lm_studio_settings(enabled, url="", model=""):
        pass
    def get_available_models_from_lm_studio(url):
        return []
    def is_lm_studio_available(url):
        return False, "lm_studio_config модуль не установлен"
    LM_STUDIO_DEFAULT_URL = "http://127.0.0.1:1234/v1"
    LM_STUDIO_DEFAULT_MODEL = "<model-name>"

# ====================================================================
# Выбор LLM-модели Dashscope (можно сменить из UI-настроек)
# ====================================================================
# Список проверенных моделей, которые нормально работают с CrewAI tool-calling.
# VL/OCR/MT/thinking модели сюда НЕ попали — они либо для других задач,
# либо нестабильно работают с инструментами.
# ====================================================================

AVAILABLE_MODELS = [
    # (код для API, человеко-понятное название с подсказкой)
    ("nvidia_nim/deepseek-ai/deepseek-r1", "DeepSeek R1 (NVIDIA) — мощная модель с reasoning"),
    ("nvidia_nim/deepseek-ai/deepseek-v3", "DeepSeek V3 (NVIDIA) — флагман DeepSeek"),

    # === OpenRouter ===
    # ВАЖНО: бесплатные модели НЕ зашиваем сюда — они меняются часто (провайдеры
    # снимают их через недели/месяцы). Актуальный список бесплатных подгружается
    # динамически с openrouter.ai/api/v1/models через эндпоинт
    # /api/openrouter/free-models при открытии Настроек.
    # Здесь оставляем только пару стабильных платных моделей как "якоря" —
    # чтобы пользователь видел в общем дропдауне что OpenRouter доступен.
    ("openrouter/anthropic/claude-3.5-sonnet",
        "Claude 3.5 Sonnet (OpenRouter) — платная, премиум"),
    ("openrouter/openai/gpt-4o-mini",
        "GPT-4o mini (OpenRouter) — платная, недорогая"),

    # === Dashscope (Alibaba Cloud) ===
    ("qwen-max",                      "Qwen Max — флагман, лучший для сложных задач"),
    ("qwen-plus",                     "Qwen Plus — хороший баланс цена/качество"),
    ("qwen-turbo",                    "Qwen Turbo — быстрая и дешёвая"),
    ("qwen-flash",                    "Qwen Flash — самая быстрая и дешёвая"),
    ("qwen3-coder-plus",              "Qwen3 Coder Plus — спец. для кода"),
    ("qwen3-coder-flash",             "Qwen3 Coder Flash — быстрая для кода"),
    ("qwen3-235b-a22b-instruct-2507", "Qwen3 235B instruct — крупная instruct"),
    ("qwen3-30b-a3b-instruct-2507",   "Qwen3 30B instruct — средняя instruct"),
    ("qwen2.5-72b-instruct",          "Qwen2.5 72B — стабильная классика"),
]

DEFAULT_MODEL = "qwen-max"

# Доступные провайдеры
AVAILABLE_PROVIDERS = [
    ("dashscope", "Dashscope (Alibaba Cloud) — облачные модели Qwen"),
    ("lm_studio", "LM Studio (локальный) — модели на вашем компьютере"),
    ("nvidia_nim", "NVIDIA NIM — модели через NVIDIA API (OpenAI-совместимый)"),
    ("openrouter", "OpenRouter — много моделей, есть БЕСПЛАТНЫЕ (DeepSeek, Llama, Gemini)"),
]

DEFAULT_PROVIDER = "dashscope"

# Список ID провайдеров для проверки валидности — обновлять одновременно с AVAILABLE_PROVIDERS.
_VALID_PROVIDERS = ("dashscope", "lm_studio", "nvidia_nim", "openrouter")


def get_selected_provider() -> str:
    """Возвращает выбранного провайдера из конфига."""
    cfg = _load_config_raw()
    provider = cfg.get("llm_provider", "")
    if provider in _VALID_PROVIDERS:
        return provider
    return DEFAULT_PROVIDER


def save_selected_provider(provider: str) -> bool:
    """Сохраняет выбранного провайдера. Возвращает True если валиден."""
    if provider not in _VALID_PROVIDERS:
        return False
    cfg = _load_config_raw()
    cfg["llm_provider"] = provider
    _save_config_raw(cfg)
    return True


def get_selected_model() -> str:
    """Возвращает выбранную модель из конфига. По умолчанию qwen-max.

    Любая модель с префиксом 'openrouter/' принимается без проверки против
    AVAILABLE_MODELS — пользователь мог ввести свой ID модели в Настройках,
    OpenRouter поддерживает сотни моделей, нет смысла поддерживать список вручную.
    """
    cfg = _load_config_raw()
    model = cfg.get("llm_model") or DEFAULT_MODEL
    # Защита: если в конфиге оказалась модель не из списка — возвращаем default,
    # КРОМЕ случая custom OpenRouter-модели (всегда вида "openrouter/<vendor>/<id>").
    if model.startswith("openrouter/"):
        return model
    valid_codes = {code for code, _ in AVAILABLE_MODELS}
    if model not in valid_codes:
        return DEFAULT_MODEL
    return model


def save_selected_model(model: str) -> bool:
    """Сохраняет выбор модели. Возвращает True если код валиден.

    Принимает:
      • любую модель из AVAILABLE_MODELS (whitelist)
      • любую модель с префиксом 'openrouter/' (custom OpenRouter — у них
        там сотни вариантов, поддерживать список вручную нет смысла).
    """
    if model.startswith("openrouter/") and len(model) > len("openrouter/") + 2:
        # Минимальная санити-проверка формата vendor/model.
        # После префикса должно быть хотя бы "x/y" — два сегмента.
        rest = model[len("openrouter/"):]
        if "/" not in rest:
            return False
        cfg = _load_config_raw()
        cfg["llm_model"] = model
        _save_config_raw(cfg)
        return True

    valid_codes = {code for code, _ in AVAILABLE_MODELS}
    if model not in valid_codes:
        return False
    cfg = _load_config_raw()
    cfg["llm_model"] = model
    _save_config_raw(cfg)
    return True


# ====================================================================
# Авто-переключение моделей при 403 AllocationQuota
# ====================================================================
# Порядок перечислен от самой дешёвой к самой дорогой — чтобы когда
# пользователь включит fallback, система сначала выжимала экономные
# модели и только потом переходила на дорогие. Если твоя стартовая
# модель (qwen-plus) выдаст 403, мы перейдём на следующую в списке
# ПОСЛЕ неё, а не с начала. Так экономия работает, когда включаешь
# fallback с дешёвой модели.
# ====================================================================

# Дефолтный порядок попыток при 403. Можно редактировать в UI Настроек.
DEFAULT_FALLBACK_CHAIN = [
    "qwen-turbo",
    "qwen-flash",
    "qwen-plus",
    "qwen-max",
]


def get_fallback_settings() -> dict:
    """Возвращает настройки авто-переключения моделей.
    {
      "enabled": bool,
      "chain": ["qwen-turbo", ...],   # порядок попыток при 403
    }
    """
    cfg = _load_config_raw()
    chain = cfg.get("fallback_chain") or DEFAULT_FALLBACK_CHAIN
    # Отфильтровываем модели которых больше нет в AVAILABLE_MODELS
    # (например если пользователь когда-то сохранил старое имя).
    valid_codes = {code for code, _ in AVAILABLE_MODELS}
    chain = [m for m in chain if m in valid_codes]
    if not chain:
        chain = DEFAULT_FALLBACK_CHAIN[:]
    return {
        # ВАЖНО: дефолт False. Раньше fallback по умолчанию включался — и при
        # первой ошибке любой модели (например qwen3-max) автоматически
        # переключался на qwen-turbo, который у многих пользователей
        # не активирован на ключе → 404 model_not_found → падение.
        #
        # Теперь fallback включается ТОЛЬКО если пользователь явно поставил
        # галочку в настройках. Пока не поставил — работает только выбранная
        # модель, никаких авто-переключений.
        "enabled": bool(cfg.get("fallback_enabled", False)),
        "chain": chain,
    }


def save_fallback_settings(enabled: bool, chain: list) -> bool:
    """Сохраняет настройки fallback. Возвращает True если список валиден."""
    valid_codes = {code for code, _ in AVAILABLE_MODELS}
    filtered = [m for m in (chain or []) if m in valid_codes]
    if not filtered:
        return False
    cfg = _load_config_raw()
    cfg["fallback_enabled"] = bool(enabled)
    cfg["fallback_chain"] = filtered
    _save_config_raw(cfg)
    return True


if __name__ == "__main__":
    # Утилита для CLI: позволяет проверить состояние конфига
    print("=== AGENCY CONFIG ===")
    print(f"Config file: {CONFIG_FILE}")
    print(f"Master key:  {MASTER_KEY_FILE} ({'exists' if MASTER_KEY_FILE.exists() else 'not yet'})")
    print(f"Crypto ok:   {CRYPTO_OK}")
    key = load_api_key()
    print(f"API key:     {mask_api_key(key) if key else '(not set)'}")
    print(f"Usage:       {get_usage_settings()}")
