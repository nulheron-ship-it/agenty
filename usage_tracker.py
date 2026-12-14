"""
Локальный трекер использования API.
Dashscope (Qwen) не отдаёт баланс через API, поэтому считаем всё сами.

Сохраняется в agency_usage.json рядом с проектом.
Атомарная запись, нечувствительно к падениям.
"""
import os
import json
from pathlib import Path
from datetime import datetime, date
from typing import Dict, Any


BASE_DIR = Path(__file__).resolve().parent
USAGE_FILE = BASE_DIR / "agency_usage.json"


def _load() -> dict:
    if not USAGE_FILE.exists():
        return {"daily": {}, "monthly": {}, "total": {"requests": 0, "input_tokens": 0, "output_tokens": 0}}
    try:
        with open(USAGE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            # Страховка от повреждённого файла
            data.setdefault("daily", {})
            data.setdefault("monthly", {})
            data.setdefault("total", {"requests": 0, "input_tokens": 0, "output_tokens": 0})
            return data
    except (json.JSONDecodeError, IOError):
        return {"daily": {}, "monthly": {}, "total": {"requests": 0, "input_tokens": 0, "output_tokens": 0}}


def _save(data: dict) -> None:
    tmp = USAGE_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, USAGE_FILE)


def record_call(input_tokens: int = 0, output_tokens: int = 0, model: str = "") -> None:
    """
    Фиксирует один вызов LLM.
    Обновляет дневную, месячную и общую статистику.
    """
    data = _load()
    today = date.today().isoformat()           # 2026-04-22
    month = today[:7]                           # 2026-04

    for bucket_key, bucket in (("daily", data["daily"]), ("monthly", data["monthly"])):
        key = today if bucket_key == "daily" else month
        entry = bucket.setdefault(key, {"requests": 0, "input_tokens": 0, "output_tokens": 0})
        entry["requests"] += 1
        entry["input_tokens"] += int(input_tokens)
        entry["output_tokens"] += int(output_tokens)

    data["total"]["requests"] += 1
    data["total"]["input_tokens"] += int(input_tokens)
    data["total"]["output_tokens"] += int(output_tokens)
    data["last_model"] = model
    data["last_update"] = datetime.now().isoformat()

    _save(data)


def _trim_old(data: dict) -> None:
    """Оставляем последние 90 дней и 24 месяца."""
    daily_keys = sorted(data["daily"].keys())
    for k in daily_keys[:-90]:
        data["daily"].pop(k, None)
    monthly_keys = sorted(data["monthly"].keys())
    for k in monthly_keys[:-24]:
        data["monthly"].pop(k, None)


def get_stats() -> Dict[str, Any]:
    """Возвращает сводку для отображения в веб-интерфейсе."""
    data = _load()
    today = date.today().isoformat()
    month = today[:7]

    today_stats = data["daily"].get(today, {"requests": 0, "input_tokens": 0, "output_tokens": 0})
    month_stats = data["monthly"].get(month, {"requests": 0, "input_tokens": 0, "output_tokens": 0})
    total_stats = data["total"]

    return {
        "today": today_stats,
        "month": month_stats,
        "total": total_stats,
        "last_update": data.get("last_update"),
        "last_model": data.get("last_model"),
    }


def check_limits(daily_request_limit: int = 0, monthly_token_limit: int = 0) -> Dict[str, Any]:
    """
    Проверяет, превышены ли лимиты, заданные пользователем.
    0 = без лимита.
    """
    stats = get_stats()
    today_req = stats["today"]["requests"]
    month_tokens = stats["month"]["input_tokens"] + stats["month"]["output_tokens"]

    result = {
        "daily_limit": daily_request_limit,
        "daily_used": today_req,
        "daily_remaining": (daily_request_limit - today_req) if daily_request_limit else None,
        "daily_exceeded": (daily_request_limit > 0 and today_req >= daily_request_limit),
        "monthly_limit": monthly_token_limit,
        "monthly_used": month_tokens,
        "monthly_remaining": (monthly_token_limit - month_tokens) if monthly_token_limit else None,
        "monthly_exceeded": (monthly_token_limit > 0 and month_tokens >= monthly_token_limit),
    }
    return result


if __name__ == "__main__":
    import json as _json
    print(_json.dumps(get_stats(), ensure_ascii=False, indent=2))
