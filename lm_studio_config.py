"""
Настройки для локального провайдера LM Studio.
Позволяет подключаться к локальному серверу LM Studio с OpenAI-совместимым API.
"""
from config import _load_config_raw, _save_config_raw

# Дефолтные значения
LM_STUDIO_DEFAULT_URL = "http://127.0.0.1:1234/v1"
LM_STUDIO_DEFAULT_MODEL = ""  # Пусто = автоопределение через /models endpoint


def get_lm_studio_settings() -> dict:
    """
    Возвращает настройки LM Studio из конфига:
    {
        "enabled": bool,           # используется ли локальный провайдер
        "url": str,                # адрес сервера (http://127.0.0.1:1234/v1)
        "model": str,              # имя модели в LM Studio
    }
    """
    cfg = _load_config_raw()
    lm_cfg = cfg.get("lm_studio", {})
    return {
        "enabled": lm_cfg.get("enabled", False),
        "url": lm_cfg.get("url", LM_STUDIO_DEFAULT_URL),
        "model": lm_cfg.get("model", LM_STUDIO_DEFAULT_MODEL),
    }


def save_lm_studio_settings(enabled: bool, url: str = "", model: str = "") -> None:
    """
    Сохраняет настройки LM Studio.
    Если url/model пусты — используются дефолтные значения.
    """
    cfg = _load_config_raw()
    if "lm_studio" not in cfg:
        cfg["lm_studio"] = {}

    cfg["lm_studio"]["enabled"] = enabled
    if url:
        cfg["lm_studio"]["url"] = url
    if model:
        cfg["lm_studio"]["model"] = model

    _save_config_raw(cfg)


def _normalize_models_url(url: str) -> str:
    """Превращает любой ввод пользователя в корректный URL endpoint /v1/models.

    Поддерживаемые варианты ввода:
      http://host:1234              -> http://host:1234/v1/models
      http://host:1234/             -> http://host:1234/v1/models
      http://host:1234/v1           -> http://host:1234/v1/models
      http://host:1234/v1/          -> http://host:1234/v1/models
      http://host:1234/v1/models    -> http://host:1234/v1/models
    """
    u = url.rstrip("/")
    if u.endswith("/v1/models"):
        return u
    if u.endswith("/v1"):
        return u + "/models"
    return u + "/v1/models"


def get_available_models_from_lm_studio(url: str) -> list:
    """
    Запрашивает список доступных моделей у LM Studio сервера.
    Возвращает список имён моделей или пустой список при ошибке.
    """
    try:
        import requests
        resp = requests.get(_normalize_models_url(url), timeout=5, proxies={"http": None, "https": None})
        if resp.status_code == 200:
            data = resp.json()
            # LM Studio возвращает {"object": "list", "data": [{"id": "model-name"}, ...]}
            models = data.get("data", [])
            return [m.get("id", "") for m in models if m.get("id")]
    except Exception:
        pass
    return []


def is_lm_studio_available(url: str) -> tuple:
    """
    Проверяет, что LM Studio сервер доступен по указанному адресу.

    Возвращает кортеж (is_available: bool, error_message: str).
    error_message пуст если всё ок, иначе содержит причину для логов/UI.
    """
    try:
        import requests
    except ImportError:
        return False, "Библиотека requests не установлена. Запустите install_deps.bat."

    target_url = _normalize_models_url(url)
    try:
        # Таймаут 10 сек — LM Studio на первом запросе может разогреваться
        resp = requests.get(target_url, timeout=10, proxies={"http": None, "https": None})
        if resp.status_code in (200, 201):
            return True, ""
        return False, f"LM Studio вернул HTTP {resp.status_code} на {target_url}"
    except requests.exceptions.ConnectionError as e:
        return False, f"Не удалось подключиться к {target_url}. Проверьте что LM Studio запущен и нажата кнопка 'Start Server'. Подробности: {str(e)[:150]}"
    except requests.exceptions.Timeout:
        return False, f"Таймаут (10 сек) при подключении к {target_url}. LM Studio загружен, но не отвечает."
    except Exception as e:
        return False, f"Ошибка проверки {target_url}: {type(e).__name__}: {str(e)[:150]}"


if __name__ == "__main__":
    # Тест
    print("=== LM STUDIO SETTINGS ===")
    settings = get_lm_studio_settings()
    print(f"Enabled: {settings['enabled']}")
    print(f"URL: {settings['url']}")
    print(f"Model: {settings['model']}")

    if settings["enabled"]:
        print(f"\nChecking availability...")
        available, err = is_lm_studio_available(settings["url"])
        print(f"Server available: {available}")
        if not available:
            print(f"  Reason: {err}")

        if available:
            models = get_available_models_from_lm_studio(settings["url"])
            print(f"Available models: {models}")
