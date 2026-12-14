"""
skills/broken_links.py — поиск битых ссылок (4xx/5xx).

Обходит страницы, собирает все исходящие ссылки (включая внешние),
проверяет каждую через HEAD-запрос. Те что вернули 4xx/5xx — кладёт в Excel.
"""

import os
from collections import defaultdict
from datetime import datetime
from urllib.parse import urljoin, urlparse

from skills.base import Skill, SkillResult, SkillParam
from skills._crawler import crawl_pages

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

try:
    import requests
    from agency_core import REALISTIC_HEADERS
    REQUESTS_OK = True
except ImportError:
    REQUESTS_OK = False
    REALISTIC_HEADERS = {}

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    OPENPYXL_OK = True
except ImportError:
    OPENPYXL_OK = False


class BrokenLinksSkill(Skill):
    code = "broken_links"
    name = "Битые ссылки (4xx/5xx)"
    description = (
        "Обходит страницы сайта и проверяет каждую найденную на них ссылку "
        "(внутреннюю и внешнюю). Те ссылки, которые вернули 4xx или 5xx, "
        "сохраняются в Excel со списком страниц, где они встретились."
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
            label="Максимум страниц для обхода",
            type="int",
            default=50,
            min_value=1,
            max_value=500,
        ),
        SkillParam(
            name="check_external",
            label="Проверять внешние ссылки",
            type="bool",
            default=True,
            required=False,
            help="Если выкл — проверяются только ссылки на тот же домен.",
        ),
    ]

    def run(self, params, on_log=None) -> SkillResult:
        if not OPENPYXL_OK or BeautifulSoup is None or not REQUESTS_OK:
            return SkillResult(
                success=False,
                summary="Не установлены зависимости (openpyxl/beautifulsoup4/requests)."
            )

        start_url = params["start_url"]
        max_pages = params["max_pages"]
        check_external = params.get("check_external", True)

        base_domain = urlparse(start_url).netloc
        self.safe_log(on_log, f"Старт поиска битых ссылок: {start_url}")

        # link_url -> список (page_where_seen, anchor_text)
        link_seen_on = defaultdict(list)
        pages_processed = 0

        # Собираем все ссылки
        for page_url, html, status in crawl_pages(start_url, max_pages, on_log=on_log):
            pages_processed += 1
            if status != 200 or not html:
                continue

            try:
                soup = BeautifulSoup(html, "lxml")
            except Exception:
                continue

            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if (not href or href.startswith("#") or href.startswith("javascript:")
                        or href.startswith("mailto:") or href.startswith("tel:")):
                    continue
                full = urljoin(page_url, href)
                if not (full.startswith("http://") or full.startswith("https://")):
                    continue

                # Если внешние не нужны — фильтруем
                if not check_external:
                    target_host = urlparse(full).netloc
                    if target_host != base_domain:
                        continue

                anchor = a.get_text(strip=True)[:80]
                link_seen_on[full].append((page_url, anchor))

        self.safe_log(on_log, f"Уникальных ссылок для проверки: {len(link_seen_on)}")

        # Проверяем каждую
        broken = []  # список dict
        for i, (link, places) in enumerate(link_seen_on.items(), start=1):
            if i % 20 == 0 or i == len(link_seen_on):
                self.safe_log(on_log, f"  Проверено {i}/{len(link_seen_on)}")

            try:
                # HEAD сначала, потом GET если HEAD не сработал — некоторые серверы
                # не любят HEAD и отвечают 405.
                resp = requests.head(link, headers=REALISTIC_HEADERS,
                                     timeout=10, allow_redirects=True)
                code = resp.status_code
                if code == 405 or code == 403:
                    # Сервер не любит HEAD — пробуем GET (только заголовки)
                    resp = requests.get(link, headers=REALISTIC_HEADERS,
                                        timeout=10, allow_redirects=True, stream=True)
                    code = resp.status_code
                    resp.close()
            except requests.exceptions.Timeout:
                broken.append({
                    "url": link,
                    "code": "TIMEOUT",
                    "places": places,
                })
                continue
            except requests.exceptions.ConnectionError:
                broken.append({
                    "url": link,
                    "code": "CONN_ERR",
                    "places": places,
                })
                continue
            except Exception as e:
                broken.append({
                    "url": link,
                    "code": f"ERR:{type(e).__name__}",
                    "places": places,
                })
                continue

            if code >= 400:
                broken.append({
                    "url": link,
                    "code": str(code),
                    "places": places,
                })

        # Сохраняем Excel
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = self.ensure_output_dir(os.getcwd(), f"broken_links_{timestamp}")
        out_path = os.path.join(out_dir, f"broken_links_{timestamp}.xlsx")

        wb = Workbook()
        ws = wb.active
        ws.title = "Битые ссылки"

        headers = ["Битая ссылка", "Код", "Кол-во упоминаний", "Где встречалась (страница: текст ссылки)"]
        ws.append(headers)
        for col_idx in range(1, 5):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="C62828")
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # Сортируем по убыванию количества упоминаний
        broken.sort(key=lambda x: -len(x["places"]))
        for b in broken:
            places_str = "\n".join(f"{p[0]}: «{p[1]}»" for p in b["places"])
            ws.append([b["url"], b["code"], len(b["places"]), places_str])

        ws.column_dimensions["A"].width = 60
        ws.column_dimensions["B"].width = 12
        ws.column_dimensions["C"].width = 18
        ws.column_dimensions["D"].width = 80
        ws.freeze_panes = "A2"

        wb.save(out_path)

        summary = (
            f"Обойдено страниц: {pages_processed}. Проверено ссылок: {len(link_seen_on)}. "
            f"Битых: {len(broken)}."
        )
        self.safe_log(on_log, summary)

        return SkillResult(
            success=True,
            summary=summary,
            output_path=out_path,
            extra={
                "pages_processed": pages_processed,
                "links_checked": len(link_seen_on),
                "broken_count": len(broken),
            },
        )
