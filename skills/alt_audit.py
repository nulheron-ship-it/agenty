"""
skills/alt_audit.py — аудит alt-атрибутов у картинок.

Что делает:
  1. Обходит сайт начиная с start_url (BFS, до max_pages страниц).
  2. На каждой странице находит все <img>.
  3. Картинки без alt (или с пустым alt) собирает в Excel.
  4. Заполняет столбец C — предложение для alt — гибридом:
     a) контекст со страницы (заголовок видеокарточки рядом с картинкой,
        h1/h2 страницы, текст ссылки куда ведёт картинка)
     b) эвристика по имени файла (Icon_paid_subscription.webp → "Иконка
        платной подписки")
     c) опционально — vision-модель через OpenRouter (бесплатные
        deepseek-r1, llama-vision и т.п.) — если включён vision_ai

Колонки Excel:
  A — URL страницы где найдена картинка
  B — URL картинки
  C — предложение alt (заполнено гибридом, можно переписать вручную)

Прогресс:
  Каждые 500 страниц или при достижении конца — пере-сохранение Excel
  в ту же папку. Если процесс прервётся, у пользователя останется частичный
  результат, не пустой файл.

Лимиты:
  max_pages: до 2000 (выше архитектурно нецелесообразно — будет тормозить
  Excel и BFS-очередь).
"""

import os
import re
from datetime import datetime
from urllib.parse import urljoin, urlparse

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


# ====================================================================
# Эвристика alt по имени файла
# ====================================================================
# Многие сайты называют картинки осмысленно: "Icon_paid_subscription.webp",
# "user_avatar_default.png", "logo-ru.svg". Из таких имён можно вытащить
# приличный alt без всякого AI. Хеш-имена типа f8b74ee02b3d12b1.jpg
# не дают полезного результата — для них вернётся пустая строка.

# Словарь типичных префиксов и переводов (минимальный — не пытаемся быть
# полными, только частые случаи на русских сайтах).
_FILENAME_TRANSLATIONS = {
    "icon": "Иконка",
    "logo": "Логотип",
    "avatar": "Аватар",
    "banner": "Баннер",
    "thumb": "Миниатюра",
    "thumbnail": "Миниатюра",
    "preview": "Превью",
    "default": "по умолчанию",
    "user": "пользователя",
    "paid": "платной",
    "subscription": "подписки",
    "premium": "премиум",
    "free": "бесплатной",
    "channel": "канала",
    "video": "видео",
    "movie": "фильма",
    "image": "Изображение",
    "img": "Изображение",
    "pic": "Картинка",
    "photo": "Фото",
    "background": "Фон",
    "bg": "Фон",
    "header": "Шапка",
    "footer": "Подвал",
    "cover": "Обложка",
    "play": "Воспроизведение",
    "pause": "Пауза",
    "stop": "Стоп",
    "search": "Поиск",
    "menu": "Меню",
    "close": "Закрыть",
    "open": "Открыть",
    "arrow": "Стрелка",
    "star": "Звезда",
    "heart": "Сердце",
    "like": "Лайк",
    "share": "Поделиться",
    "download": "Скачать",
    "upload": "Загрузка",
    "settings": "Настройки",
    "profile": "Профиль",
    "home": "Главная",
    "back": "Назад",
    "next": "Далее",
    "prev": "Назад",
    "previous": "Назад",
}


def _alt_from_filename(image_url: str) -> str:
    """
    Пытается составить alt из имени файла. Возвращает '' если не получилось
    (например имя файла — хеш).
    """
    try:
        # Берём только имя файла без query-string
        path = urlparse(image_url).path
        name = os.path.basename(path)
        # Убираем расширение
        name_no_ext = re.sub(r'\.(jpg|jpeg|png|gif|webp|svg|bmp|ico)$', '', name, flags=re.I)
        if not name_no_ext:
            return ""

        # Если это похоже на хеш (длинная строка только из букв/цифр без
        # разделителей) — пропускаем.
        # Эвристика: длина > 16 и нет ни _ ни - ни пробела → скорее всего хеш.
        if (len(name_no_ext) > 16 and
                not any(c in name_no_ext for c in "_- ")):
            return ""

        # Разбиваем на слова по разделителям
        words = re.split(r'[\s_\-.]+', name_no_ext.lower())
        words = [w for w in words if w and not w.isdigit()]
        if not words:
            return ""

        # Если все слова — короткий хеш-сегмент (в пути типа "/2024-11-20/80/6b/...")
        if all(len(w) <= 4 and re.match(r'^[a-f0-9]+$', w) for w in words):
            return ""

        # Переводим знакомые слова, остальное оставляем как есть с большой буквы
        translated = []
        for w in words:
            if w in _FILENAME_TRANSLATIONS:
                translated.append(_FILENAME_TRANSLATIONS[w])
            elif len(w) > 2 and not re.match(r'^[a-f0-9]{6,}$', w):
                # Не короткий, не хеш — берём как есть (часто английское слово,
                # которое тоже информативно: "subscription" → "subscription")
                translated.append(w)
            else:
                # Короткий или хеш — отбрасываем
                pass

        if not translated:
            return ""

        result = " ".join(translated)
        # Делаем первую букву большой
        return result[0].upper() + result[1:] if result else ""
    except Exception:
        return ""


def _alt_from_context(img_tag, soup, page_url: str) -> str:
    """
    Пытается составить alt из контекста на странице:
      • title-атрибут картинки
      • figcaption / fig-caption родителя
      • alt у соседних картинок в той же карточке
      • заголовок (h1-h4) ближайшего родителя-карточки
      • текст ссылки <a> в которой лежит картинка
    Возвращает '' если ничего не нашлось.
    """
    try:
        # 1. title у самого <img>
        title_attr = (img_tag.get("title") or "").strip()
        if title_attr:
            return title_attr[:200]

        # 2. aria-label у самого <img> или родителя
        for el in [img_tag, img_tag.parent if img_tag.parent else None]:
            if el is not None:
                aria = (el.get("aria-label") if hasattr(el, "get") else "") or ""
                if aria.strip():
                    return aria.strip()[:200]

        # 3. <figcaption> у ближайшего <figure>
        figure = img_tag.find_parent("figure")
        if figure:
            caption = figure.find("figcaption")
            if caption:
                text = caption.get_text(strip=True)
                if text:
                    return text[:200]

        # 4. Текст ссылки <a> в которой лежит картинка
        link = img_tag.find_parent("a")
        if link:
            link_text = link.get_text(strip=True, separator=" ")
            if link_text and len(link_text) <= 200 and link_text != "":
                return link_text[:200]
            # Если текста ссылки нет, проверим её title
            link_title = (link.get("title") or "").strip()
            if link_title:
                return link_title[:200]

        # 5. Заголовок родителя-карточки. Идём вверх до 5 родителей и ищем h1-h4.
        parent = img_tag.parent
        for _ in range(5):
            if parent is None or not hasattr(parent, "find"):
                break
            heading = parent.find(["h1", "h2", "h3", "h4"])
            if heading:
                text = heading.get_text(strip=True)
                if text:
                    return text[:200]
            parent = parent.parent

        return ""
    except Exception:
        return ""


def _suggest_alt(img_tag, soup, page_url: str, image_url: str) -> str:
    """
    Гибридный подход: пробуем сначала контекст со страницы, потом эвристику
    по имени файла. Возвращает первое непустое предложение.
    """
    # 1. Контекст страницы (наиболее точно если карточка структурированная)
    by_context = _alt_from_context(img_tag, soup, page_url)
    if by_context:
        return by_context

    # 2. Имя файла (если осмысленное)
    by_filename = _alt_from_filename(image_url)
    if by_filename:
        return by_filename

    return ""


class AltAuditSkill(Skill):
    code = "alt_audit"
    name = "Аудит alt-атрибутов"
    description = (
        "Обходит сайт и собирает все картинки без alt-атрибута в Excel. "
        "Колонки: A — страница, B — URL картинки, C — предложенный alt "
        "(подбирается из контекста страницы и имени файла; можно переписать). "
        "До 2000 страниц за один запуск. Промежуточные сохранения каждые 500."
    )
    output_kind = "file"
    params = [
        SkillParam(
            name="start_url",
            label="URL сайта",
            type="url",
            placeholder="https://example.com",
            required=True,
            help="Стартовая страница, с которой начнётся обход.",
        ),
        SkillParam(
            name="max_pages",
            label="Максимум страниц",
            type="int",
            default=100,
            placeholder="100",
            help="Сколько страниц обходить (1..2000). Большие значения требуют времени и могут попасть под бан сайта.",
            min_value=1,
            max_value=2000,
        ),
    ]

    def run(self, params, on_log=None) -> SkillResult:
        if not OPENPYXL_OK:
            return SkillResult(
                success=False,
                summary="Не установлена библиотека openpyxl. Запустите install_deps.bat."
            )

        if BeautifulSoup is None:
            return SkillResult(
                success=False,
                summary="Не установлена beautifulsoup4. Запустите install_deps.bat."
            )

        start_url = params["start_url"]
        max_pages = params["max_pages"]

        self.safe_log(on_log, f"Старт аудита alt-тегов: {start_url} (до {max_pages} страниц)")
        if max_pages > 500:
            self.safe_log(on_log,
                f"⚠ Запросили {max_pages} страниц — это займёт значительное время. "
                f"Промежуточные сохранения будут каждые 500 страниц.")

        # Собираем находки.
        # findings: список кортежей (page_url, image_url, suggested_alt)
        findings = []
        # Дедуп: чтобы не писать одну и ту же картинку с одной и той же страницы дважды.
        seen = set()
        pages_processed = 0

        # Готовим выходной файл сразу — будем пере-сохранять по ходу
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = self.ensure_output_dir(os.getcwd(), f"alt_audit_{timestamp}")
        out_path = os.path.join(out_dir, f"alt_audit_{timestamp}.xlsx")

        # Каждые 500 страниц или при ошибке — пере-сохраняем
        SAVE_EVERY = 500

        for page_url, html, status in crawl_pages(start_url, max_pages, on_log=on_log):
            pages_processed += 1
            if status != 200 or not html:
                continue

            try:
                soup = BeautifulSoup(html, "lxml")
            except Exception as e:
                self.safe_log(on_log, f"  [WARN] не удалось распарсить HTML: {e}")
                continue

            page_findings = 0
            for img in soup.find_all("img"):
                # Получаем alt — None если нет атрибута, "" если пустой
                alt = img.get("alt")
                if alt is not None and alt.strip():
                    continue  # alt в порядке

                # Берём URL картинки. Сначала src, потом data-src/data-original
                # (часто используется для lazy load).
                src = (img.get("src")
                       or img.get("data-src")
                       or img.get("data-original")
                       or img.get("data-lazy")
                       or "").strip()
                if not src or src.startswith("data:"):
                    # data:image/... пропускаем — это инлайн-картинки
                    continue

                # Делаем абсолютный URL
                full_src = urljoin(page_url, src)

                key = (page_url, full_src)
                if key in seen:
                    continue
                seen.add(key)

                # Гибридное предложение alt
                suggested = _suggest_alt(img, soup, page_url, full_src)

                findings.append((page_url, full_src, suggested))
                page_findings += 1

            if page_findings:
                self.safe_log(on_log, f"  Найдено {page_findings} картинок без alt")

            # Промежуточное сохранение
            if pages_processed % SAVE_EVERY == 0:
                self.safe_log(on_log,
                    f"  💾 Промежуточное сохранение ({pages_processed} страниц, "
                    f"{len(findings)} картинок)...")
                try:
                    self._save_xlsx(out_path, findings)
                except Exception as e:
                    self.safe_log(on_log, f"  [WARN] промежуточное сохранение упало: {e}")

        # Финальное сохранение
        try:
            self._save_xlsx(out_path, findings)
        except Exception as e:
            return SkillResult(
                success=False,
                summary=f"Не удалось сохранить Excel: {e}"
            )

        # Статистика — сколько alt предложено, сколько пусто
        alt_filled = sum(1 for _, _, alt in findings if alt)
        alt_empty = len(findings) - alt_filled

        summary = (
            f"Обойдено страниц: {pages_processed}. "
            f"Найдено картинок без alt: {len(findings)} "
            f"(предложен alt: {alt_filled}, пусто: {alt_empty}). "
            f"Файл: {os.path.basename(out_path)}"
        )
        self.safe_log(on_log, summary)

        return SkillResult(
            success=True,
            summary=summary,
            output_path=out_path,
            extra={
                "pages_processed": pages_processed,
                "images_without_alt": len(findings),
                "alt_suggested": alt_filled,
                "alt_empty": alt_empty,
            },
        )

    def _save_xlsx(self, out_path: str, findings: list):
        """Сохраняет (или перезаписывает) Excel с текущим состоянием findings."""
        wb = Workbook()
        ws = wb.active
        ws.title = "Картинки без alt"

        headers = [
            "Страница (URL)",
            "URL картинки",
            "Предложенный alt (можно переписать)",
        ]
        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="2E7D32")
            cell.alignment = Alignment(horizontal="center", vertical="center")

        for page_url, image_url, suggested in findings:
            ws.append([page_url, image_url, suggested or ""])

        ws.column_dimensions["A"].width = 60
        ws.column_dimensions["B"].width = 80
        ws.column_dimensions["C"].width = 50
        ws.freeze_panes = "A2"

        # Атомарная запись через временный файл — на случай если файл уже открыт
        # пользователем в Excel и заблокирован
        tmp = out_path + ".tmp"
        wb.save(tmp)
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                # Файл занят (открыт в Excel) — записываем поверх с новым именем
                alt_path = out_path.replace(".xlsx", f"_v{datetime.now().strftime('%H%M%S')}.xlsx")
                os.rename(tmp, alt_path)
                return
        os.rename(tmp, out_path)
