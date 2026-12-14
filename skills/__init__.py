"""
skills/ — детерминированные SEO-скилы. Запускаются без LLM.

Каждый скил — это Python-класс с:
  • code                — короткий идентификатор для UI/API
  • name                — человекочитаемое имя для UI
  • description         — что делает
  • params_schema       — описание параметров (URL, max_pages и т.д.)
  • run(params, on_log) — выполнение, возвращает SkillResult

Скилы запускаются из app.py через эндпоинт /api/skill/run.
Они также могут быть вызваны как тулзы агентами CrewAI.

Регистрация: добавь экземпляр в SKILLS_REGISTRY в этом файле.
"""

from skills.base import Skill, SkillResult, SkillParam
from skills.alt_audit import AltAuditSkill
from skills.meta_duplicates import MetaDuplicatesSkill
from skills.broken_links import BrokenLinksSkill
from skills.headings_audit import HeadingsAuditSkill
from skills.sitemap_validate import SitemapValidateSkill

# Реестр скилов. Порядок важен — в таком порядке они показываются в UI.
SKILLS_REGISTRY = [
    AltAuditSkill(),
    MetaDuplicatesSkill(),
    HeadingsAuditSkill(),
    BrokenLinksSkill(),
    SitemapValidateSkill(),
]

# Индекс для быстрого поиска по коду
SKILLS_BY_CODE = {s.code: s for s in SKILLS_REGISTRY}


def get_skill(code: str):
    """Вернёт скил по коду или None."""
    return SKILLS_BY_CODE.get(code)


def list_skills():
    """Список всех скилов с метаданными для UI."""
    return [s.metadata() for s in SKILLS_REGISTRY]


__all__ = [
    "Skill", "SkillResult", "SkillParam",
    "SKILLS_REGISTRY", "SKILLS_BY_CODE",
    "get_skill", "list_skills",
]
