"""
Проверка sitemap.xml на соответствие требованиям поисковых систем.

Проверяет:
  - количество URL (<= 50 000);
  - размер файла (<= 50 МБ);
  - принадлежность URL одному домену;
  - дубликаты URL;
  - длину URL (<= 2048 символов);
  - длину значений служебных тегов (lastmod, changefreq, priority).

Парсинг через iterparse — память не раздувается на больших картах.
"""
import xml.etree.ElementTree as ET
from urllib.request import urlopen


def validate_sitemap(sitemap_url: str) -> None:
    """Валидирует sitemap.xml по URL и печатает найденные ошибки."""
    url_count = 0
    max_file_size = 50 * 1024 * 1024  # 50 МБ
    current_file_size = 0
    domain = None
    urls = set()

    # iterparse работает ЛЕНИВО — читает поток по мере итерации.
    # Поэтому цикл должен быть ВНУТРИ with-блока, иначе к моменту чтения
    # response уже будет закрыт и iterparse упадёт с I/O-ошибкой.
    with urlopen(sitemap_url) as response:
        context = ET.iterparse(response, events=('start', 'end'))

        for event, elem in context:
            if event == 'start':
                if elem.tag.endswith('}url'):
                    url_count += 1
                elif elem.tag.endswith('}loc'):
                    # elem.text может быть None (пустой тег <loc/>), страхуемся.
                    url = (elem.text or '').strip()
                    if not url:
                        continue

                    # Первый URL задаёт ожидаемый домен.
                    if not domain:
                        domain = '/'.join(url.split('/')[0:3])
                    if not url.startswith(domain):
                        print(f'Ошибка: {url} не соответствует домену {domain}')

                    if url in urls:
                        print(f'Ошибка: дублирующийся URL — {url}')
                    else:
                        urls.add(url)
                        current_file_size += len(ET.tostring(elem, encoding='utf-8'))
                        if len(url) > 2048:
                            print(f'Ошибка: URL превышает лимит в 2048 символов — {url}')

                elif elem.tag.endswith(('lastmod', 'changefreq', 'priority')):
                    text = elem.text or ''
                    if len(text) > 100:
                        print(f'Ошибка: содержимое тега {elem.tag} превышает 100 символов — {text}')

            # Очищаем элемент ТОЛЬКО на событии end — иначе iterparse теряет содержимое
            # ДО того, как мы его прочитали. Это был баг старой версии.
            elif event == 'end':
                elem.clear()

    # Итоговые проверки.
    if url_count > 50000:
        print(f'Ошибка: количество URL ({url_count}) превышает лимит в 50 000.')
    if current_file_size > max_file_size:
        print(f'Ошибка: размер файла ({current_file_size / (1024 * 1024):.2f} МБ) превышает лимит в 50 МБ.')

    if url_count <= 50000 and current_file_size <= max_file_size:
        print(f'Sitemap.xml валидный. URL найдено: {url_count}, размер: {current_file_size / 1024:.1f} КБ.')


if __name__ == '__main__':
    sitemap_url = input('Введите URL sitemap.xml: ').strip()
    validate_sitemap(sitemap_url)
