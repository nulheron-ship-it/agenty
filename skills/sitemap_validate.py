"""
skills/sitemap_validate.py — валидация sitemap.xml.

Основан на исходном sitemap_parser.py (он лежал в проекте, но никуда не подключался).
Адаптирован под единую API скилов: возвращает текст-отчёт + краткое summary.

Проверки:
  • количество URL ≤ 50 000
  • размер файла ≤ 50 МБ
  • все URL принадлежат одному домену
  • дубликаты URL
  • длина URL ≤ 2048 символов
  • длина значений lastmod / changefreq / priority ≤ 100 символов
"""

import os
import xml.etree.ElementTree as ET
from datetime import datetime
from urllib.request import urlopen, Request

from skills.base import Skill, SkillResult, SkillParam


class SitemapValidateSkill(Skill):
    code = "sitemap_validate"
    name = "Валидация sitemap.xml"
    description = (
        "Скачивает sitemap.xml по URL и проверяет соответствие требованиям "
        "поисковиков: лимиты, дубликаты, домен, длина URL и метаданных. "
        "Отчёт сохраняется текстовым файлом."
    )
    output_kind = "file"
    params = [
        SkillParam(
            name="sitemap_url",
            label="URL sitemap.xml",
            type="url",
            placeholder="https://example.com/sitemap.xml",
            required=True,
            help="Прямая ссылка на файл sitemap.xml.",
        ),
    ]

    def run(self, params, on_log=None) -> SkillResult:
        sitemap_url = params["sitemap_url"]
        self.safe_log(on_log, f"Скачиваю sitemap: {sitemap_url}")

        errors = []
        url_count = 0
        max_file_size = 50 * 1024 * 1024
        current_file_size = 0
        domain = None
        urls = set()

        try:
            req = Request(sitemap_url, headers={"User-Agent": "Mozilla/5.0 (Agenty SEO Audit)"})
            # iterparse работает ЛЕНИВО — поэтому весь цикл должен быть ВНУТРИ
            # with-блока, иначе response закроется и iterparse упадёт.
            with urlopen(req, timeout=30) as response:
                context = ET.iterparse(response, events=("start", "end"))
                for event, elem in context:
                    if event == "start":
                        if elem.tag.endswith("}url"):
                            url_count += 1
                        elif elem.tag.endswith("}loc"):
                            url = (elem.text or "").strip()
                            if not url:
                                continue
                            if not domain:
                                domain = "/".join(url.split("/")[0:3])
                            if not url.startswith(domain):
                                errors.append(f"URL {url} не соответствует домену {domain}")
                            if url in urls:
                                errors.append(f"Дублирующийся URL: {url}")
                            else:
                                urls.add(url)
                                current_file_size += len(ET.tostring(elem, encoding="utf-8"))
                                if len(url) > 2048:
                                    errors.append(f"URL > 2048 символов: {url[:80]}...")
                        elif elem.tag.endswith(("lastmod", "changefreq", "priority")):
                            text = elem.text or ""
                            if len(text) > 100:
                                errors.append(f"Тег {elem.tag} > 100 симв: {text[:60]}")
                    elif event == "end":
                        elem.clear()
        except Exception as e:
            return SkillResult(
                success=False,
                summary=f"Не удалось скачать или распарсить sitemap: {type(e).__name__}: {e}"
            )

        # Финальные проверки
        if url_count > 50000:
            errors.append(f"Количество URL ({url_count}) превышает лимит в 50 000")
        if current_file_size > max_file_size:
            errors.append(
                f"Размер ({current_file_size / (1024*1024):.2f} МБ) > лимита 50 МБ"
            )

        # Формируем отчёт
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = self.ensure_output_dir(os.getcwd(), f"sitemap_validate_{timestamp}")
        out_path = os.path.join(out_dir, f"sitemap_validate_{timestamp}.txt")

        report = []
        report.append("Валидация sitemap.xml")
        report.append("=" * 50)
        report.append(f"URL:    {sitemap_url}")
        report.append(f"Дата:   {datetime.now().isoformat(timespec='seconds')}")
        report.append(f"Домен:  {domain or 'не определён'}")
        report.append(f"URL'ов найдено: {url_count}")
        report.append(f"Размер: {current_file_size / 1024:.1f} КБ")
        report.append("")
        if errors:
            report.append(f"Найдено ошибок: {len(errors)}")
            report.append("-" * 50)
            for i, err in enumerate(errors, 1):
                report.append(f"{i}. {err}")
        else:
            report.append("Ошибок не найдено. Sitemap соответствует требованиям.")

        text_report = "\n".join(report)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text_report)

        summary = (
            f"URL'ов: {url_count}, размер {current_file_size/1024:.1f} КБ. "
            + (f"Ошибок: {len(errors)}" if errors else "Без ошибок.")
        )
        self.safe_log(on_log, summary)

        return SkillResult(
            success=True,
            summary=summary,
            output_path=out_path,
            extra={
                "url_count": url_count,
                "size_bytes": current_file_size,
                "errors_count": len(errors),
                "is_valid": len(errors) == 0,
            },
        )
