# v1.7.22 — багфикс агентов (file_writer / кэш / QA-заглушки)

Три критических бага, из-за которых агенты выдавали ложный успех.

## Баг 1: file_writer писал в корень, а run_python_script искал в session_dir
- FileWriterTool от crewai_tools принимал directory='' от модели и писал
  в корень проекта, игнорируя directory=session_dir.
- Заменён на собственную тулзу File Writer, которая ВСЕГДА пишет в session_dir
  и игнорирует directory переданный моделью. Имя файла санитизируется (basename).

## Баг 2: CrewAI кэшировал результаты тулз
- Повторный вызов run_python_script с теми же аргументами возвращал
  закэшированную ошибку "файл не найден", не запуская скрипт.
- Кэш отключён (cache_function → False) для: execute_code_tool, file_writer,
  file_reader, run_skill_tool, scrape_tool, get_page_info, check_site_availability,
  crawl_site_links, check_sitemap_xml.

## Баг 3: QA переписывал код Кодера заглушкой print('УСПЕХ!')
- Усилен backstory критика: запрет писать заглушки, запрет заменять код Кодера,
  требование проверять файл через file_reader перед перезаписью, честный
  Final Answer о реальном результате.
