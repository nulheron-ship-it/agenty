"""
Генератор .docx-отчётов в стиле пример-файла пользователя (Site_Issues_Report.docx).

Формат отчёта:
  - заголовок документа (название сайта + дата);
  - краткий пролог;
  - для каждой проблемы:
      * жирный заголовок проблемы;
      * текст описания;
      * список кликабельных URL проблемных страниц;
      * (опционально) скриншот;
      * блок рекомендации в конце проблемы.

Использует python-docx — ставится без админки: pip install python-docx

ВАЖНО: функция build_report_docx() спроектирована так, что её можно
вызывать и из кода, и зарегистрировать как @tool для CrewAI-агентов.
"""
import os
import json
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

try:
    from docx import Document
    from docx.shared import Pt, Cm, RGBColor, Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    DOCX_AVAILABLE = True
except ImportError:
    DOCX_AVAILABLE = False


def _add_hyperlink(paragraph, url: str, text: str, color: str = "0563C1"):
    """
    Добавляет кликабельную гиперссылку в параграф.
    python-docx не имеет прямого API, приходится работать с XML.
    """
    part = paragraph.part
    r_id = part.relate_to(
        url,
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )

    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)

    new_run = OxmlElement("w:r")
    rPr = OxmlElement("w:rPr")

    c = OxmlElement("w:color")
    c.set(qn("w:val"), color)
    rPr.append(c)

    u = OxmlElement("w:u")
    u.set(qn("w:val"), "single")
    rPr.append(u)

    new_run.append(rPr)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    new_run.append(t)

    hyperlink.append(new_run)
    paragraph._p.append(hyperlink)
    return hyperlink


def build_report_docx(
    output_path: str,
    site_name: str,
    report_date: Optional[str] = None,
    intro: str = "Собрали немного небольших проблематик.",
    problems: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    Собирает .docx отчёт.

    problems: список словарей вида:
        {
            "title": "Отсутствие H1 на страницах сайта",
            "description": "Отсутствует H1 у конечных видео shorts:",
            "urls": ["https://example.com/a", "https://example.com/b"],
            "screenshot": "/абсолютный/путь/к/screenshot.png",   # опционально
            "recommendation": "ставим делаем н1 из названия"     # опционально
        }

    Возвращает абсолютный путь к созданному файлу.
    """
    if not DOCX_AVAILABLE:
        raise RuntimeError("python-docx не установлен. Выполните: pip install python-docx")

    if report_date is None:
        report_date = datetime.now().strftime("%m.%Y")

    if problems is None:
        problems = []

    doc = Document()

    # Стили для документа
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)

    # Заголовок: жирный, как в пример-файле ("Example. 06.2024.")
    title_par = doc.add_paragraph()
    title_run = title_par.add_run(f"{site_name}. {report_date}.")
    title_run.bold = True
    title_run.font.size = Pt(14)

    # Пролог
    doc.add_paragraph(intro)

    # Проблемы
    for idx, problem in enumerate(problems, 1):
        # Заголовок проблемы — жирным, в стиле маркированного списка
        p = doc.add_paragraph(style="List Bullet")
        run = p.add_run(problem.get("title", f"Проблема {idx}"))
        run.bold = True

        # Описание
        description = problem.get("description", "").strip()
        if description:
            doc.add_paragraph(description)

        # Список URL — каждая ссылка на отдельной строке, кликабельная
        urls = problem.get("urls", []) or []
        for url in urls:
            if not url:
                continue
            link_par = doc.add_paragraph()
            _add_hyperlink(link_par, url, url)

        # Скриншот, если есть
        screenshot = problem.get("screenshot")
        if screenshot and os.path.exists(screenshot):
            try:
                img_par = doc.add_paragraph()
                img_par.alignment = WD_ALIGN_PARAGRAPH.CENTER
                img_run = img_par.add_run()
                img_run.add_picture(screenshot, width=Inches(6))
            except Exception as e:
                # Не роняем отчёт, если картинка битая
                doc.add_paragraph(f"[Не удалось вставить скриншот: {e}]")

        # Рекомендация — с дефисом в начале, как в пример-файле
        recommendation = problem.get("recommendation", "").strip()
        if recommendation:
            rec_par = doc.add_paragraph()
            rec_run = rec_par.add_run(f"- {recommendation}")
            rec_run.italic = True

    # Подпись в конце
    footer_par = doc.add_paragraph()
    footer_run = footer_par.add_run(
        f"\nОтчёт сгенерирован: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    )
    footer_run.italic = True
    footer_run.font.color.rgb = RGBColor(0x80, 0x80, 0x80)
    footer_run.font.size = Pt(9)

    # Убеждаемся, что папка назначения существует
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    doc.save(output_path)
    return os.path.abspath(output_path)


def build_report_from_json(json_input: str, output_path: str) -> str:
    """
    Обёртка для вызова агентом: принимает JSON-строку со структурой отчёта.

    Структура JSON:
    {
        "site_name": "example.com",
        "report_date": "04.2026",     # опционально
        "intro": "...",                # опционально
        "problems": [
            {
                "title": "...",
                "description": "...",
                "urls": ["...", "..."],
                "screenshot": "...",   # опционально
                "recommendation": "..."
            }
        ]
    }
    """
    data = json.loads(json_input)
    return build_report_docx(
        output_path=output_path,
        site_name=data.get("site_name", "Неизвестный сайт"),
        report_date=data.get("report_date"),
        intro=data.get("intro", "Собрали немного небольших проблематик."),
        problems=data.get("problems", []),
    )


if __name__ == "__main__":
    # Тестовый запуск — генерируем демо-отчёт в стиле пример-файла пользователя
    example = {
        "site_name": "example.com",
        "report_date": datetime.now().strftime("%m.%Y"),
        "intro": "Собрали немного небольших проблематик.",
        "problems": [
            {
                "title": "Отсутствие H1 на страницах сайта",
                "description": "Отсутствует H1 у конечных страниц:",
                "urls": [
                    "https://example.com/page1/",
                    "https://example.com/page2/",
                ],
                "recommendation": "ставим делаем H1 из названия страницы",
            },
            {
                "title": "Ссылка на несуществующую страницу пагинации",
                "description": "На главной найдена ссылка на 404:",
                "urls": ["https://example.com/page-2/"],
                "recommendation": "убрать ссылку или сделать 301-редирект",
            },
        ],
    }
    path = build_report_docx(
        output_path=os.path.join(
            os.path.dirname(__file__), f"demo_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.docx"
        ),
        **example,
    )
    print(f"Demo report: {path}")
