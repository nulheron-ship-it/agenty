"""
agency_learning.py — память агентств с мини-knowledge-graph поверх JSON-файла.

ИДЕЯ:
  Раньше память была плоским списком "уроков" — текстов с тегами (role, domain).
  При накоплении 50+ уроков их становится трудно фильтровать, агент видит
  весь хлам сразу: советы про example.com, про docx, про timeout — все вместе.

  Теперь добавлен лёгкий граф знаний — без Neo4j и других серверов:
    nodes  — сущности (домен сайта, тулза, ошибка, технология).
    edges  — связи ("ошибка X произошла при работе с сайтом Y", "тулза Z
             помогла исправить ошибку X").

  Когда агент запрашивает уроки для текущей задачи — мы сначала извлекаем
  сущности из самой задачи (например URL "example.com" → нода site:example.com),
  а потом достаём из графа всё, что с этими сущностями связано: предыдущие
  ошибки на этом сайте, какие тулзы помогали, какие — ломались. Получается
  таргетированная подсказка вместо стены текста.

  Старая API сохранена: add_lesson, get_lessons_for_agent, save_run_result —
  все продолжают работать. Новый API: query_graph_for_task.
"""

import json
import os
import re
from datetime import datetime
from typing import List, Dict, Any, Optional, Set

# Путь к файлу памяти - в той же папке, где лежит этот скрипт
MEMORY_FILE = os.path.join(os.path.dirname(__file__), "agency_memory.json")


# ====================================================================
# Извлечение сущностей из текста
# ====================================================================
# Это очень примитивная NER: regex по доменам и нескольким паттернам.
# Цель — не идеальное распознавание, а склеивание уроков о example.com
# в одну группу, отдельно от уроков про vk.com, и т.д.

_DOMAIN_RE = re.compile(r'\b([a-z0-9][a-z0-9\-]*\.[a-z]{2,}(?:\.[a-z]{2,})?)\b', re.IGNORECASE)
_ERROR_PATTERNS = [
    (re.compile(r'\bbrotli\b', re.IGNORECASE), "tech:brotli"),
    (re.compile(r'\b(403|forbidden)\b', re.IGNORECASE), "error:http_403"),
    (re.compile(r'\b(404|not\s*found)\b', re.IGNORECASE), "error:http_404"),
    (re.compile(r'\btimeout\b', re.IGNORECASE), "error:timeout"),
    (re.compile(r'\bquota\b', re.IGNORECASE), "error:quota"),
    (re.compile(r'\bsitemap\b', re.IGNORECASE), "concept:sitemap"),
    (re.compile(r'\brobots\.?txt\b', re.IGNORECASE), "concept:robots_txt"),
    (re.compile(r'\bplaywright\b', re.IGNORECASE), "tech:playwright"),
    (re.compile(r'\bcrewai\b', re.IGNORECASE), "tech:crewai"),
    (re.compile(r'\b(spa|react|vue|next\.js)\b', re.IGNORECASE), "concept:spa"),
    (re.compile(r'\bjson\b', re.IGNORECASE), "concept:json"),
    (re.compile(r'\bdocx\b', re.IGNORECASE), "format:docx"),
    (re.compile(r'\bxlsx?\b', re.IGNORECASE), "format:xlsx"),
    (re.compile(r'\bpdf\b', re.IGNORECASE), "format:pdf"),
]
# Стоп-слова — частые слова которые ложно матчатся как доменные имена
_DOMAIN_STOPWORDS = {
    "v1.0", "v1.1", "v1.2", "v1.5", "v2.0", "py", "js", "ts", "css",
    "md", "txt", "log", "tmp", "ini", "cfg", "yaml", "yml", "html",
    "min.js", "min.css", "test.py", "main.py",
    # Часто встречающиеся в текстах "имена файлов / технологий", которые
    # выглядят как домены, но ими не являются.
    "robots.txt", "sitemap.xml", "package.json", "config.json",
    "tsconfig.json", "main.css", "index.html", "index.js", "main.js",
    "next.js", "nuxt.js", "vue.js", "node.js",
}


def _extract_entities(text: str) -> Set[str]:
    """
    Достаёт из текста множество сущностей в формате 'тип:идентификатор'.
    Идентификаторы:
      site:<домен>             — упоминание URL/домена
      error:<тип ошибки>       — http_403, http_404, timeout, quota
      tech:<технология>        — brotli, playwright, crewai
      concept:<понятие>        — sitemap, robots_txt, spa, json
      format:<формат>          — docx, xlsx, pdf
    """
    entities: Set[str] = set()
    if not text:
        return entities

    # Полные URL — у них есть схема, надёжнее.
    for url_match in re.finditer(r'https?://([^\s/]+)', text, re.IGNORECASE):
        host = url_match.group(1).lower()
        host = host.split(':')[0]  # без порта
        if host.startswith('www.'):
            host = host[4:]
        if host and '.' in host and host not in _DOMAIN_STOPWORDS:
            entities.add(f"site:{host}")

    # Чистые домены без http:// (example.com в тексте без схемы)
    for m in _DOMAIN_RE.finditer(text):
        candidate = m.group(1).lower()
        if candidate in _DOMAIN_STOPWORDS:
            continue
        parts = candidate.split('.')
        if len(parts) < 2:
            continue
        if parts[-1].isdigit():
            continue
        if not (2 <= len(parts[-1]) <= 6) or not parts[-1].isalpha():
            continue
        entities.add(f"site:{candidate}")

    # Технологии и понятия
    for pattern, entity in _ERROR_PATTERNS:
        if pattern.search(text):
            entities.add(entity)

    return entities


# ====================================================================
# AgencyMemory — теперь с графом
# ====================================================================

class AgencyMemory:
    """
    Память для конгломерата агентов. Сохраняет:
      - Уроки (плоский список с тегами role+domain) — старый API.
      - Knowledge graph: узлы (сущности) + рёбра (связи между ними).

    Граф пишется атомарно в тот же agency_memory.json — без отдельного хранилища.
    """

    def __init__(self):
        self.memory = self._load_memory()

    def _load_memory(self) -> Dict[str, Any]:
        """Загружает память из файла или создаёт новую.
        Делает ленивые миграции: domain="general" для старых уроков,
        пустой 'graph' если нет.
        """
        if os.path.exists(MEMORY_FILE):
            try:
                with open(MEMORY_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)

                # Миграция 1: domain="general" для старых уроков.
                migrated = False
                for role in ("researcher", "coder", "critic", "general"):
                    for lesson in data.get("lessons", {}).get(role, []) or []:
                        if "domain" not in lesson:
                            lesson["domain"] = "general"
                            migrated = True
                if migrated:
                    print("[ПАМЯТЬ] Выполнена миграция старых уроков к формату с доменами.")

                # Миграция 2: добавить пустой граф если нет.
                if "graph" not in data:
                    data["graph"] = {
                        "nodes": {},   # node_id -> {label, type, mentions, ...}
                        "edges": [],   # [{from, to, type, weight, last_seen}]
                    }
                    print("[ПАМЯТЬ] Инициализирован knowledge graph (пустой).")
                return data
            except (json.JSONDecodeError, IOError):
                pass

        # Новая память
        return {
            "created_at": datetime.now().isoformat(),
            "total_runs": 0,
            "successful_runs": 0,
            "lessons": {
                "researcher": [],
                "coder": [],
                "critic": [],
                "general": []
            },
            "error_patterns": [],
            "success_patterns": [],
            "graph": {
                "nodes": {},
                "edges": [],
            },
        }

    def save(self):
        """Сохраняет память в файл атомарно (tmp → replace)."""
        self.memory["updated_at"] = datetime.now().isoformat()
        tmp_file = MEMORY_FILE + ".tmp"
        with open(tmp_file, 'w', encoding='utf-8') as f:
            json.dump(self.memory, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, MEMORY_FILE)
        print(f"[ПАМЯТЬ] Сохранено {len(self.memory['lessons']['researcher'])} уроков для researcher")
        print(f"[ПАМЯТЬ] Сохранено {len(self.memory['lessons']['coder'])} уроков для coder")
        print(f"[ПАМЯТЬ] Сохранено {len(self.memory['lessons']['critic'])} уроков для critic")
        graph = self.memory.get("graph", {})
        print(f"[ПАМЯТЬ] Граф: {len(graph.get('nodes', {}))} узлов, "
              f"{len(graph.get('edges', []))} связей")

    # ----------------------------------------------------------------
    # СТАРЫЙ API — уроки. Полностью совместим с предыдущей версией.
    # Дополнительно теперь индексирует уроки в граф.
    # ----------------------------------------------------------------

    # Максимум уроков на роль. При переполнении вытесняются самые старые
    # уроки с наименьшим числом повторений (seen). Без лимита память растёт
    # бесконечно, а backstory агента превращается в стену текста, в которой
    # слабые модели теряют нить (наблюдалось на Qwen3-30B/gpt-oss-120b).
    MAX_LESSONS_PER_ROLE = 60

    @staticmethod
    def _norm_words(text: str) -> Set[str]:
        """Нормализованное множество слов для сравнения текстов урока."""
        words = re.findall(r'[a-zа-яё0-9_.\-]{3,}', (text or "").lower())
        return set(words)

    def add_lesson(self, agent_role: str, lesson: str, category: str = "general",
                   domain: str = "general"):
        """
        Добавляет урок в память.

        Умное поведение (v1.7.25):
          • Почти-дубликаты СЛИВАЮТСЯ: если новый урок пересекается с существующим
            на ≥80% слов (Jaccard), вместо добавления копии увеличивается счётчик
            seen и обновляется last_seen. Так одна и та же ошибка, случившаяся
            10 раз, остаётся ОДНИМ уроком с seen=10 — а не десятью строками.
          • Лимит на роль (MAX_LESSONS_PER_ROLE): при переполнении вытесняется
            самый старый редко повторявшийся урок.
        Дополнительно извлекает сущности из текста урока в knowledge graph.
        """
        if agent_role not in self.memory["lessons"]:
            agent_role = "general"

        if domain not in ("seo", "code", "general"):
            domain = "general"

        # Сжимаем многострочные stacktrace.
        if category == "error" and lesson:
            first_line = lesson.strip().splitlines()[0] if lesson.strip() else lesson
            lesson = first_line[:300]
        else:
            lesson = (lesson or "")[:500]

        if not lesson.strip():
            return

        bucket = self.memory["lessons"][agent_role]
        new_words = self._norm_words(lesson)

        # ── Слияние почти-дубликатов (Jaccard ≥ 0.8) ──
        for existing in bucket:
            if existing.get("domain", "general") != domain:
                continue
            if existing["content"] == lesson:
                # Точный дубликат — только счётчик
                existing["seen"] = existing.get("seen", 1) + 1
                existing["last_seen"] = datetime.now().isoformat()
                return
            old_words = self._norm_words(existing["content"])
            if new_words and old_words:
                union = new_words | old_words
                inter = new_words & old_words
                if union and (len(inter) / len(union)) >= 0.8:
                    existing["seen"] = existing.get("seen", 1) + 1
                    existing["last_seen"] = datetime.now().isoformat()
                    # Более свежая формулировка обычно точнее — обновляем текст
                    existing["content"] = lesson
                    print(f"[ПАМЯТЬ] Урок-дубликат слит (seen={existing['seen']}): {lesson[:50]}...")
                    return

        # ── Новый урок ──
        bucket.append({
            "content": lesson,
            "category": category,
            "domain": domain,
            "created_at": datetime.now().isoformat(),
            "last_seen": datetime.now().isoformat(),
            "seen": 1,
            "run_id": self.memory.get("total_runs", 0)
        })
        print(f"[ПАМЯТЬ] Добавлен урок для {agent_role} (домен: {domain}): {lesson[:50]}...")

        # ── Вытеснение при переполнении ──
        # Выкидываем урок с минимальным (seen, last_seen): редкий и старый.
        # Ошибки защищены повышающим коэффициентом — их терять дороже всего.
        if len(bucket) > self.MAX_LESSONS_PER_ROLE:
            def evict_score(l):
                seen = l.get("seen", 1)
                if l.get("category") == "error":
                    seen *= 3  # ошибки живут дольше
                return (seen, l.get("last_seen", l.get("created_at", "")))
            bucket.sort(key=evict_score)
            evicted = bucket.pop(0)
            print(f"[ПАМЯТЬ] Вытеснен старый урок: {evicted['content'][:50]}...")

        # Индексируем урок в граф.
        self._index_lesson_into_graph(lesson, category, domain)

    def _index_lesson_into_graph(self, lesson_text: str, category: str, domain: str):
        """Извлекает сущности из текста урока и кладёт их в граф."""
        entities = _extract_entities(lesson_text)
        if not entities:
            return

        graph = self.memory.setdefault("graph", {"nodes": {}, "edges": []})
        nodes = graph["nodes"]
        now = datetime.now().isoformat()

        # Создаём/обновляем узлы.
        for entity_id in entities:
            if entity_id not in nodes:
                node_type, _, label = entity_id.partition(":")
                nodes[entity_id] = {
                    "label": label or entity_id,
                    "type": node_type or "unknown",
                    "mentions": 0,
                    "first_seen": now,
                    "last_seen": now,
                    "lessons": [],
                    "domains": [],
                    "categories": [],
                }
            node = nodes[entity_id]
            node["mentions"] = node.get("mentions", 0) + 1
            node["last_seen"] = now

            lessons_list = node.setdefault("lessons", [])
            lesson_short = lesson_text[:200]
            if lesson_short not in lessons_list:
                lessons_list.append(lesson_short)
                if len(lessons_list) > 10:
                    lessons_list.pop(0)

            domains_list = node.setdefault("domains", [])
            if domain not in domains_list:
                domains_list.append(domain)

            categories_list = node.setdefault("categories", [])
            if category not in categories_list:
                categories_list.append(category)

        # Рёбра между парами сущностей: example site:example.com — co_mentioned — tech:brotli.
        entity_list = sorted(entities)
        for i, a in enumerate(entity_list):
            for b in entity_list[i + 1:]:
                self._add_or_strengthen_edge(a, b, "co_mentioned", now)

    def _add_or_strengthen_edge(self, a: str, b: str, edge_type: str, ts: str):
        """Если ребра между a и b нет — создаёт. Если есть — увеличивает weight."""
        graph = self.memory.setdefault("graph", {"nodes": {}, "edges": []})
        edges = graph["edges"]

        # Нормализуем направление: алфавитно.
        if a > b:
            a, b = b, a

        for edge in edges:
            if edge["from"] == a and edge["to"] == b and edge.get("type") == edge_type:
                edge["weight"] = edge.get("weight", 1) + 1
                edge["last_seen"] = ts
                return

        edges.append({
            "from": a,
            "to": b,
            "type": edge_type,
            "weight": 1,
            "last_seen": ts,
        })

    def add_error_pattern(self, error: str, solution: str):
        """
        Добавляет паттерн ошибки и её решение.
        Дедуп (v1.7.25): если такая же ошибка уже есть — увеличивается счётчик
        и обновляется решение (свежее обычно точнее), а не плодится копия.
        """
        for p in self.memory.get("error_patterns", []):
            if p.get("error") == error:
                p["count"] = p.get("count", 1) + 1
                p["solution"] = solution  # свежее решение точнее
                p["last_seen"] = datetime.now().isoformat()
                print(f"[ПАМЯТЬ] Паттерн ошибки повторился ({p['count']}×): {error[:50]}...")
                return
        self.memory["error_patterns"].append({
            "error": error,
            "solution": solution,
            "count": 1,
            "last_seen": datetime.now().isoformat()
        })
        print(f"[ПАМЯТЬ] Запомнен паттерн ошибки: {error[:50]}...")

    def add_success_pattern(self, pattern: str):
        """Добавляет успешный паттерн поведения."""
        self.memory["success_patterns"].append({
            "pattern": pattern,
            "count": 1,
            "last_used": datetime.now().isoformat()
        })

    # ----------------------------------------------------------------
    # СТАРЫЙ API — чтение уроков.
    # ----------------------------------------------------------------

    def get_lessons_for_agent(self, agent_role: str, domain: str = "general",
                              task_text: Optional[str] = None,
                              max_lessons: int = 12) -> List[str]:
        """
        Уроки для агента — с ранжированием по релевантности (v1.7.25).

        Раньше возвращались ВСЕ уроки домена. После 30-50 запусков это стена
        текста: советы про example.com, docx, таймауты — всё вперемешку. Слабые
        модели теряют в ней нить, сильные — тратят внимание на нерелевантное.

        Теперь каждый урок получает очки:
          • пересечение слов с текстом ТЕКУЩЕЙ задачи (главный сигнал)
          • категория: ошибки важнее советов (не повторять ошибки — приоритет)
          • сколько раз урок повторялся (seen) — устойчивые паттерны важнее
          • свежесть — новое вытесняет старое при равенстве
        Возвращаются top-N (по умолчанию 12).

        Если task_text не передан — поведение как раньше (все уроки домена),
        для обратной совместимости.
        """
        if domain not in ("seo", "code", "general"):
            domain = "general"

        def _is_relevant(lesson_obj: dict) -> bool:
            lesson_domain = lesson_obj.get("domain", "general")
            return lesson_domain == "general" or lesson_domain == domain

        def _fmt(lesson_obj: dict) -> str:
            prefix = "[ОШИБКА]" if lesson_obj.get('category') == 'error' else \
                     "[УСПЕХ]" if lesson_obj.get('category') == 'success' else \
                     "[СОВЕТ]"
            seen = lesson_obj.get("seen", 1)
            seen_mark = f" (повторялось {seen}×)" if seen >= 3 else ""
            return f"- {prefix}: {lesson_obj['content']}{seen_mark}"

        # Собираем кандидатов: общие + роль-специфичные
        candidates = []
        for lesson in self.memory["lessons"].get("general", []):
            if _is_relevant(lesson):
                candidates.append(lesson)
        for lesson in self.memory["lessons"].get(agent_role, []):
            if _is_relevant(lesson):
                candidates.append(lesson)

        if not candidates:
            return []

        # Без текста задачи — старое поведение (всё, без ранжирования)
        if not task_text:
            return [_fmt(l) for l in candidates]

        # ── Ранжирование ──
        task_words = self._norm_words(task_text)

        def score(lesson_obj: dict) -> float:
            s = 0.0
            # 1. Пересечение слов с задачей — главный сигнал (0..10)
            lw = self._norm_words(lesson_obj["content"])
            if task_words and lw:
                overlap = len(task_words & lw)
                s += min(overlap * 2.0, 10.0)
            # 2. Категория: ошибки ценнее
            cat = lesson_obj.get("category")
            if cat == "error":
                s += 3.0
            elif cat == "success":
                s += 1.5
            # 3. Устойчивость: повторяющиеся уроки важнее
            s += min(lesson_obj.get("seen", 1) * 0.5, 3.0)
            # 4. Свежесть: лёгкий бонус недавним урокам
            last = lesson_obj.get("last_seen", lesson_obj.get("created_at", ""))
            if last >= (datetime.now().strftime("%Y-%m-") + "01"):
                s += 0.5
            return s

        ranked = sorted(candidates, key=score, reverse=True)
        return [_fmt(l) for l in ranked[:max_lessons]]

    def get_error_solutions(self) -> Dict[str, str]:
        """Возвращает словарь {ошибка: решение}."""
        return {p["error"]: p["solution"] for p in self.memory.get("error_patterns", [])}

    # ----------------------------------------------------------------
    # НОВЫЙ API — knowledge graph.
    # ----------------------------------------------------------------

    def query_graph_for_task(self, task_text: str, max_nodes: int = 6) -> List[Dict[str, Any]]:
        """
        Главная точка использования графа: «что мы уже знаем про эту задачу?»

        Извлекает сущности из текста задачи (example.com → site:example.com),
        достаёт узлы графа для этих сущностей плюс их соседей по co_mentioned.
        Возвращает список словарей с компактной инфой о каждом релевантном узле.
        """
        entities = _extract_entities(task_text)
        if not entities:
            return []

        graph = self.memory.get("graph", {})
        nodes = graph.get("nodes", {})
        edges = graph.get("edges", [])

        # 1) Стартовые узлы — те что есть в графе.
        relevant_ids: Set[str] = set()
        for ent in entities:
            if ent in nodes:
                relevant_ids.add(ent)

        # 2) Соседи по co_mentioned.
        for edge in edges:
            f, t = edge["from"], edge["to"]
            if f in relevant_ids and t not in relevant_ids:
                relevant_ids.add(t)
            elif t in relevant_ids and f not in relevant_ids:
                relevant_ids.add(f)

        if not relevant_ids:
            return []

        # 3) Сортировка по mentions desc, last_seen desc.
        scored = []
        for ent_id in relevant_ids:
            node = nodes.get(ent_id, {})
            scored.append((
                node.get("mentions", 0),
                node.get("last_seen", ""),
                ent_id,
                node,
            ))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)

        result = []
        for _, _, ent_id, node in scored[:max_nodes]:
            result.append({
                "entity": ent_id,
                "label": node.get("label", ent_id),
                "type": node.get("type", "unknown"),
                "mentions": node.get("mentions", 0),
                "categories": node.get("categories", []),
                "lessons": list(node.get("lessons", []))[-3:],  # последние 3
            })
        return result

    # ----------------------------------------------------------------
    # Запуски
    # ----------------------------------------------------------------

    def increment_run(self, success: bool = False):
        """Увеличивает счётчик запусков."""
        self.memory["total_runs"] = self.memory.get("total_runs", 0) + 1
        if success:
            self.memory["successful_runs"] = self.memory.get("successful_runs", 0) + 1

    def get_stats(self) -> str:
        """Возвращает статистику работы."""
        total = self.memory.get("total_runs", 0)
        successful = self.memory.get("successful_runs", 0)
        rate = (successful / total * 100) if total > 0 else 0
        return (f"Всего запусков: {total}, Успешных: {successful}, "
                f"Процент успеха: {rate:.1f}%")


# Глобальный экземпляр памяти
agency_memory = AgencyMemory()


def get_learning_context(agent_role: str, domain: str = "general",
                         task_text: Optional[str] = None) -> str:
    """
    Возвращает контекст обучения для агента.

    Если передан task_text — дополнительно подгружаются релевантные узлы
    knowledge graph: "когда ты раньше работал с example.com, столкнулся с brotli,
    помогло — Playwright. Когда видел SPA — Crawl Site Links падает на пустоте."

    Возвращает многострочный текст для вставки в backstory агента.
    """
    lessons = agency_memory.get_lessons_for_agent(agent_role, domain=domain,
                                                  task_text=task_text)

    # Дополнение из графа (только если есть текст задачи).
    graph_section = ""
    if task_text:
        related = agency_memory.query_graph_for_task(task_text, max_nodes=5)
        if related:
            lines = []
            for r in related:
                cats = ",".join(r["categories"]) if r["categories"] else ""
                tag = f"[{r['type']}]"
                head = (
                    f"{tag} {r['label']} (упоминалось {r['mentions']} раз"
                    f"{', категории: ' + cats if cats else ''}):"
                )
                lines.append(head)
                for l in r["lessons"]:
                    lines.append(f"   • {l}")
            graph_section = (
                "\n\nРЕЛЕВАНТНЫЙ ОПЫТ ПО ЭТОЙ ЗАДАЧЕ (knowledge graph):\n"
                + "\n".join(lines)
            )

    if not lessons and not graph_section:
        return "У тебя пока нет сохранённых уроков. Действуй по best practices."

    lessons_text = "\n".join(lessons) if lessons else "(уроков для этого агента пока нет)"
    stats = agency_memory.get_stats()
    domain_label = {"seo": "SEO-аудит", "code": "Разработка", "general": "Общие"}.get(domain, domain)

    return f"""
═══════════════════════════════════════════════════
НАКОПЛЕННЫЙ ОПЫТ (из {agency_memory.memory.get('total_runs', 0)} запусков)
{stats}
Домен текущей задачи: {domain_label}

Используй эти уроки в своей работе:
{lessons_text}{graph_section}

═══════════════════════════════════════════════════
"""


def save_run_result(success: bool, errors: List[str] = None, insights: List[str] = None,
                    domain: str = "general"):
    """Сохраняет результат запуска и извлекает уроки."""
    agency_memory.increment_run(success)

    if errors:
        for error in errors:
            agency_memory.add_lesson("critic", error, "error", domain=domain)

    if insights:
        for insight in insights:
            agency_memory.add_lesson("general", insight, "tip", domain=domain)

    agency_memory.save()
