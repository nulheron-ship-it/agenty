"""
skills/meta_duplicates.py — поиск дубликатов meta-тегов.

Находит:
  • повторяющиеся <title>
  • повторяющиеся <meta name="description">
  • пустые / отсутствующие meta

Результат — Excel с двумя листами:
  • "Дубликаты title"      — группы страниц с одинаковым title
  • "Дубликаты description" — группы страниц с одинаковым description
"""

import os
from collections import defaultdict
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


class MetaDuplicatesSkill(Skill):
    code = "meta_duplicates"
    name = "Дубликаты meta-тегов"
    description = (
        "Обходит сайт и находит страницы с одинаковыми title/description, "
        "а также страницы где эти теги пусты или отсутствуют. Результат — "
        "Excel с двумя листами по типу проблемы."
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
                summary="Не установлены openpyxl или beautifulsoup4. Запустите install_deps.bat."
            )

        start_url = params["start_url"]
        max_pages = params["max_pages"]

        self.safe_log(on_log, f"Старт аудита дубликатов meta: {start_url}")

        # title -> список URL, description -> список URL
        title_index = defaultdict(list)
        desc_index = defaultdict(list)
        empty_title = []
        empty_desc = []
        pages_processed = 0

        for page_url, html, status in crawl_pages(start_url, max_pages, on_log=on_log):
            pages_processed += 1
            if status != 200 or not html:
                continue

            try:
                soup = BeautifulSoup(html, "lxml")
            except Exception:
                continue

            # Title
            title_tag = soup.find("title")
            title_text = title_tag.get_text(strip=True) if title_tag else ""
            if not title_text:
                empty_title.append(page_url)
            else:
                title_index[title_text].append(page_url)

            # Meta description
            desc_tag = soup.find("meta", attrs={"name": "description"})
            desc_text = ""
            if desc_tag:
                desc_text = (desc_tag.get("content") or "").strip()
            if not desc_text:
                empty_desc.append(page_url)
            else:
                desc_index[desc_text].append(page_url)

        # Фильтруем — только настоящие дубли (>=2 страниц с одинаковым)
        title_dups = {t: urls for t, urls in title_index.items() if len(urls) > 1}
        desc_dups = {d: urls for d, urls in desc_index.items() if len(urls) > 1}

        # Сохраняем Excel
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = self.ensure_output_dir(os.getcwd(), f"meta_duplicates_{timestamp}")
        out_path = os.path.join(out_dir, f"meta_duplicates_{timestamp}.xlsx")

        wb = Workbook()
        # Удаляем дефолтный лист
        wb.remove(wb.active)

        # Лист 1: Дубликаты title
        ws1 = wb.create_sheet("Дубликаты title")
        self._write_duplicates_sheet(ws1, "title", title_dups, empty_title)

        # Лист 2: Дубликаты description
        ws2 = wb.create_sheet("Дубликаты description")
        self._write_duplicates_sheet(ws2, "description", desc_dups, empty_desc)

        wb.save(out_path)

        summary = (
            f"Обойдено страниц: {pages_processed}. "
            f"Дубликатов title: {len(title_dups)} групп. "
            f"Дубликатов description: {len(desc_dups)} групп. "
            f"Без title: {len(empty_title)}. Без description: {len(empty_desc)}."
        )
        self.safe_log(on_log, summary)

        return SkillResult(
            success=True,
            summary=summary,
            output_path=out_path,
            extra={
                "pages_processed": pages_processed,
                "title_duplicate_groups": len(title_dups),
                "desc_duplicate_groups": len(desc_dups),
                "empty_title": len(empty_title),
                "empty_desc": len(empty_desc),
            },
        )

    def _write_duplicates_sheet(self, ws, kind, duplicates, empty_list):
        """Заполняет лист дубликатов одного типа."""
        headers = [f"Текст {kind}", "Кол-во страниц", "URL страниц (через ;)"]
        ws.append(headers)
        for col_idx in range(1, 4):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="C62828")
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # Сортируем по количеству дублей по убыванию
        sorted_dups = sorted(duplicates.items(), key=lambda x: -len(x[1]))
        for text, urls in sorted_dups:
            ws.append([text, len(urls), "; ".join(urls)])

        # Раздел "пустые / отсутствуют"
        if empty_list:
            ws.append([])
            ws.append([f"Страницы БЕЗ {kind} (пусто или нет тега)", len(empty_list), ""])
            cell = ws.cell(row=ws.max_row, column=1)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="E65100")
            for url in empty_list:
                ws.append(["", "", url])

        ws.column_dimensions["A"].width = 60
        ws.column_dimensions["B"].width = 18
        ws.column_dimensions["C"].width = 80
        ws.freeze_panes = "A2"
