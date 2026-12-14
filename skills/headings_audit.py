"""
skills/headings_audit.py — аудит структуры заголовков h1-h6.

Проверяет:
  • Отсутствие h1
  • Несколько h1 на странице (множественные h1 — антипаттерн)
  • Пропуски уровней (h1 → h3 без h2 — плохо для SEO/доступности)

Результат — Excel с одним листом, где каждая строка — проблемная страница.
"""

import os
from datetime import datetime

from skills.base import Skill, SkillResult, SkillParam
from skills._crawler import crawl_pages

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    OPENPYXL_OK = True
except ImportError:
    OPENPYXL_OK = False


class HeadingsAuditSkill(Skill):
    code = "headings_audit"
    name = "Аудит заголовков (h1-h6)"
    description = (
        "Обходит сайт и для каждой страницы анализирует структуру заголовков. "
        "Находит: отсутствующие h1, множественные h1, пропуски уровней (h1→h3). "
        "Результат — Excel с проблемными страницами и описанием проблемы."
    )
    output_kind = "file"
    params = [
        SkillParam(
            name="start_url",
            label="URL сайта",
            type="url",
            placeholder="https://example.com",
            required=True,
        ),
        SkillParam(
            name="max_pages",
            label="Максимум страниц",
            type="int",
            default=100,
            min_value=1,
            max_value=2000,
        ),
    ]

    def run(self, params, on_log=None) -> SkillResult:
        if not OPENPYXL_OK or BeautifulSoup is None:
            return SkillResult(
                success=False,
                summary="Не установлены openpyxl или beautifulsoup4."
            )

        start_url = params["start_url"]
        max_pages = params["max_pages"]
        self.safe_log(on_log, f"Старт аудита заголовков: {start_url}")

        # rows: [(page_url, problem, h1_count, structure_brief)]
        rows = []
        pages_processed = 0
        ok_pages = 0

        for page_url, html, status in crawl_pages(start_url, max_pages, on_log=on_log):
            pages_processed += 1
            if status != 200 or not html:
                continue

            try:
                soup = BeautifulSoup(html, "lxml")
            except Exception:
                continue

            # Собираем заголовки в порядке появления
            headings_order = []
            for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
                level = int(tag.name[1])
                text = tag.get_text(strip=True)[:80]
                headings_order.append((level, text))

            h1_count = sum(1 for lv, _ in headings_order if lv == 1)
            problems = []

            if h1_count == 0:
                problems.append("Нет h1")
            elif h1_count > 1:
                problems.append(f"Много h1 ({h1_count})")

            # Проверка пропусков уровней
            prev_level = 0
            for lv, _ in headings_order:
                if prev_level > 0 and lv > prev_level + 1:
                    problems.append(f"Пропуск: h{prev_level}→h{lv}")
                    break
                prev_level = lv

            if not problems:
                ok_pages += 1
                continue

            # Структура — компактно
            struct_brief = " > ".join(f"h{lv}" for lv, _ in headings_order[:10])
            if len(headings_order) > 10:
                struct_brief += f" ... ({len(headings_order)} всего)"

            rows.append((page_url, ", ".join(problems), h1_count, struct_brief))

        # Сохраняем Excel
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = self.ensure_output_dir(os.getcwd(), f"headings_audit_{timestamp}")
        out_path = os.path.join(out_dir, f"headings_audit_{timestamp}.xlsx")

        wb = Workbook()
        ws = wb.active
        ws.title = "Проблемы заголовков"

        headers = ["Страница", "Проблемы", "h1 кол-во", "Структура заголовков"]
        ws.append(headers)
        for col_idx in range(1, 5):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="6A1B9A")
            cell.alignment = Alignment(horizontal="center", vertical="center")

        for r in rows:
            ws.append(r)

        ws.column_dimensions["A"].width = 60
        ws.column_dimensions["B"].width = 30
        ws.column_dimensions["C"].width = 12
        ws.column_dimensions["D"].width = 60
        ws.freeze_panes = "A2"

        wb.save(out_path)

        summary = (
            f"Обойдено страниц: {pages_processed}. "
            f"Без проблем: {ok_pages}. С проблемами: {len(rows)}."
        )
        self.safe_log(on_log, summary)

        return SkillResult(
            success=True,
            summary=summary,
            output_path=out_path,
            extra={
                "pages_processed": pages_processed,
                "pages_ok": ok_pages,
                "pages_with_problems": len(rows),
            },
        )
