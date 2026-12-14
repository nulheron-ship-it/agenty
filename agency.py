"""
Альтернативная CLI точка входа — запуск агентства без веб-интерфейса.

Раньше agency.py содержал захардкоженный API-ключ и дублировал создание
агентов и инструментов. Теперь это тонкая обёртка поверх AgencyFactory
из agency_core.py — единый источник правды.

Ключ берётся из:
  1. Переменной окружения DASHSCOPE_API_KEY;
  2. Зашифрованного agency_config.json (см. config.py);
  3. Если ничего нет — понятная ошибка с подсказкой.
"""
import sys
import traceback

# Защита от падений из-за эмодзи в Windows-консоли
sys.stdout.reconfigure(encoding='utf-8')

from agency_core import AgencyFactory
from agency_learning import agency_memory, save_run_result
from config import load_api_key


def main():
    if not load_api_key():
        print("ОШИБКА: API-ключ не задан.")
        print("Задайте его одним из способов:")
        print("  1. Запустите веб-интерфейс (python app.py) и откройте Настройки.")
        print("  2. Установите переменную окружения DASHSCOPE_API_KEY.")
        print("  3. python -c \"from config import save_api_key; save_api_key('sk-...')\"")
        sys.exit(1)

    # Параметры задачи — те же, что в старой версии agency.py, но вынесены сюда,
    # чтобы не дублировать их в agency_core.py.
    task_description = (
        "Зайди на https://yandex.ru/support/webmaster/controlling-robot/sitemap.html "
        "и вытащи технические требования к sitemap.xml. Составь список правил. "
        "Затем напиши скрипт проверки sitemap на Python с использованием iterparse "
        "и сохрани его в файл sitemap_parser.py. После этого запусти скрипт, "
        "проанализируй ошибки и исправляй файл, пока не получишь успешный запуск."
    )

    run_success = False
    run_errors = []
    run_insights = []
    # Для CLI-варианта домен фиксированный — задача про sitemap относится к SEO.
    # Если захочешь другие задачи, просто поменяй константу или сделай аргумент CLI.
    domain = "seo"

    try:
        factory = AgencyFactory(domain=domain)
        result, session_dir = factory.run(task_description=task_description)
        run_success = True
        print("\n########################")
        print(f"Папка результатов: {session_dir}")
        print("ИТОГОВЫЙ РЕЗУЛЬТАТ:")
        print(result)

        run_insights.append("Последовательная цепочка researcher → coder → critic работает эффективно")

    except Exception as e:
        error_msg = f"Критическая ошибка запуска: {str(e)}"
        run_errors.append(error_msg)
        print(f"\n[ОШИБКА] Запуск провалился: {str(e)}")
        traceback.print_exc()

    finally:
        save_run_result(
            success=run_success,
            errors=run_errors,
            insights=run_insights,
            domain=domain,
        )
        print(f"\n[ПАМЯТЬ] {agency_memory.get_stats()}")


if __name__ == "__main__":
    main()
