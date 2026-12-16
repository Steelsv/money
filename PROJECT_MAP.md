# PROJECT_MAP — Lead Radar (`c:\antigravity\money`)

## Стек
- Python 3.11, `aiogram` 3.15+, `fastapi` + `uvicorn`, `httpx`, `feedparser`, `aiosqlite`, `asyncpg`, `pydantic-settings`, `jinja2`, `pytest`
- Хранение: SQLite (`data/leads.db`), PostgreSQL (`asyncpg` для вакансий), статический хостинг GitHub Pages (`docs/`), деплой бота на Render (`render.yaml`)

## Дерево ключевых папок и файлов
- `.github/workflows/` — `pipeline.yml`, `fl_radar.yml` (CI/CD пайплайны)
- `src/`
  - `config.py`, `db.py` — настройки (`pydantic-settings`) и слой SQLite
  - `scraper.py` — асинхронный сбор и SHA-256 дедупликация лидов
  - `fl_ai.py` — AI-скоринг и фильтрация заказов
  - `publisher.py` — публикация тизеров/алертов в Telegram-каналы
  - `bot.py` — FastAPI webhook + aiogram-бот с оплатой Telegram Stars (XTR)
  - `seo_builder.py`, `templates/stack_page.html` — генерация SEO-страниц в `docs/`
  - `icons.py`, `ui_icons.py` — иконки и визуальные хелперы
  - `vacancies/` — подсистема вакансий: `models.py`, `schema.sql`, `storage.py`, `quality.py`, `antifraud.py`, `matcher.py`, `access.py`, `dispatcher.py`, `router.py`, `worker.py`, `sources/` (`habr_career.py`, `hh_client.py`, `tg_jobs.py`, `kadrof.py`, `budu.py`)
- `scripts/post_helper.py` — вспомогательный скрипт постинга
- `docs/` — статический SEO-каталог (`index.html`, `*-remote-contracts.html`, `sitemap.xml`, `robots.txt`)
- `data/` — `leads.db`, `leads_latest.csv`, `sent_hashes.json`
- `tests/` — тесты `pytest` (`test_pipeline.py`, `test_fl_ai_v24.py`, `test_vacancies_*.py`)
- Корень: `requirements.txt`, `pytest.ini`, `render.yaml`, `verify_setup.py`, `.env`, `.env.example`, `README.md`, `PLAN.md`, `MARKETING_POSTS.md`

## Точки входа
- Web/Bot сервер: `src.bot:app` (эндпоинт `/health`, webhook для `aiogram`)
- Пайплайн: `python -m src.scraper` -> `python -m src.publisher` -> `python -m src.seo_builder`
- Воркер вакансий: `src/vacancies/worker.py`

## Ключевые конфиги
- `.env` / `.env.example` — токены (`BOT_TOKEN`, `WEBHOOK_URL`, `WEBHOOK_SECRET`), ID каналов (`PUBLIC_CHANNEL_ID`, `VIP_CHANNEL_ID`, `ADMIN_*`), цены (`STARS_PRICE_SUB`, `STARS_PRICE_CSV`)
- `render.yaml` — конфигурация веб-сервиса Render
- `pytest.ini` — `pythonpath = .`, `testpaths = tests`

## Команды запуска, сборки и проверки
- Установка зависимостей: `pip install -r requirements.txt`
- Запуск веб-сервера/бота: `uvicorn src.bot:app --host 0.0.0.0 --port 8000`
- Сбор / публикация / генерация SEO: `python -m src.scraper`, `python -m src.publisher`, `python -m src.seo_builder`
- Проверка окружения и тесты: `python verify_setup.py` и `pytest -q`
