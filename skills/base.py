"""
skills/base.py — общий каркас для всех SEO-скилов.

Skill — абстрактный класс. Каждый конкретный скил наследуется и реализует:
  • metadata() — возвращает code/name/description/params_schema (для UI).
  • run(params, on_log) — выполняет работу, возвращает SkillResult.

SkillResult содержит путь к файлу-результату (если есть) и текстовое summary
для отображения в UI.

Скилы НЕ должны вызывать LLM. Это детерминированные инструменты.
Если нужен LLM — это уже не скил, а агент или гибридная "бригада".
"""

import os
from dataclasses import dataclass, field
from typing import Callable, Dict, Any, List, Optional


@dataclass
class SkillParam:
    """Описание одного параметра для UI/валидации."""
    name: str                       # имя в payload
    label: str                      # подпись для UI
    type: str = "string"            # "string" | "int" | "bool" | "url"
    default: Any = None
    required: bool = True
    placeholder: str = ""
    help: str = ""                  # подсказка под полем
    min_value: Optional[int] = None
    max_value: Optional[int] = None


@dataclass
class SkillResult:
    """Что вернул скил после run()."""
    success: bool
    summary: str                          # краткое описание для UI
    output_path: Optional[str] = None     # абсолютный путь к файлу (если есть)
    extra: Dict[str, Any] = field(default_factory=dict)  # любые доп. метрики

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "summary": self.summary,
            "output_path": self.output_path,
            "extra": self.extra,
        }


class Skill:
    """Базовый класс. Наследуйся и переопредели code/name/description/params + run()."""

    code: str = ""           # уникальный идентификатор (snake_case)
    name: str = ""           # человекочитаемое имя
    description: str = ""    # что делает скил
    params: List[SkillParam] = []   # описание параметров
    output_kind: str = "file"       # "file" | "text" | "none"

    def metadata(self) -> dict:
        """Сериализуемое описание скила — для отдачи в UI."""
        return {
            "code": self.code,
            "name": self.name,
            "description": self.description,
            "output_kind": self.output_kind,
            "params": [
                {
                    "name": p.name, "label": p.label, "type": p.type,
                    "default": p.default, "required": p.required,
                    "placeholder": p.placeholder, "help": p.help,
                    "min_value": p.min_value, "max_value": p.max_value,
                }
                for p in self.params
            ],
        }

    def validate_params(self, raw: dict) -> dict:
        """
        Простая валидация параметров. Возвращает очищенный dict,
        выкидывает ValueError если что-то не так.
        """
        cleaned: Dict[str, Any] = {}
        for p in self.params:
            value = raw.get(p.name)
            # Пустая строка трактуется как отсутствие значения.
            if isinstance(value, str) and not value.strip():
                value = None

            if value is None:
                if p.required and p.default is None:
                    raise ValueError(f"Параметр '{p.name}' обязателен.")
                cleaned[p.name] = p.default
                continue

            # Приведение типов
            if p.type == "int":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise ValueError(f"Параметр '{p.name}' должен быть целым числом.")
                if p.min_value is not None and value < p.min_value:
                    value = p.min_value
                if p.max_value is not None and value > p.max_value:
                    value = p.max_value
            elif p.type == "bool":
                value = str(value).lower() in ("true", "1", "yes", "on")
            elif p.type in ("string", "url"):
                value = str(value).strip()

            cleaned[p.name] = value

        return cleaned

    def run(self, params: Dict[str, Any], on_log: Callable[[str], None] = None) -> SkillResult:
        """
        Выполняет скил. Должен быть переопределён в наследниках.

        params  — провалидированный dict (после validate_params)
        on_log  — функция для прогресса в UI (опционально)
        """
        raise NotImplementedError("Скил должен реализовать run()")

    # ---- утилиты для скилов ----

    @staticmethod
    def safe_log(on_log, message: str):
        """Безопасный вызов on_log — если callback не передан, тихо игнорируем."""
        if on_log:
            try:
                on_log(message)
            except Exception:
                pass

    @staticmethod
    def ensure_output_dir(base_dir: str, subdir: str = None) -> str:
        """Создаёт папку для результатов скила, возвращает её путь.

        По умолчанию — base_dir/Documents/Skill_Otchet/<скил>_<дата_время>/.
        Это унифицирует расположение с агентскими отчётами:
          Documents/LM_Otchet/...    ← агенты
          Documents/Skill_Otchet/... ← скилы

        Если subdir передан — используется как имя подпапки внутри Skill_Otchet.
        """
        from datetime import datetime
        root = os.path.join(base_dir, "Documents", "Skill_Otchet")
        os.makedirs(root, exist_ok=True)
        if subdir is None:
            # Имя сессии = дата+время+тег скила (тег вычислится в каждом скиле,
            # сюда передаётся через override).
            subdir = "session_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(root, subdir)
        os.makedirs(path, exist_ok=True)
        return path
