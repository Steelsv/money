# PLAN.md — Автоматический агрегатор удалённых B2B/IT-контрактов (Telegram Stars + Programmatic SEO)

## 1. Суть продукта и модель монетизации

Ниша — автоматизированный радар высокооплачиваемых удалённых IT-контрактов, грантов и B2B-заказов для разработчиков и агентств, собираемый скриптами из открытых API и RSS-лент без затрат на LLM и ручную модерацию. Скрипт нормализует, дедуплицирует и ранжирует лиды по бюджету и стеку, формируя ежедневную базу в формате CSV и ленту карточек в закрытом VIP-канале Telegram. Монетизация построена на рекуррентной 30-дневной подписке через [Telegram Stars (`XTR`)](https://docs.aiogram.dev/en/latest/api/methods/create_invoice_link.html) (например, 250 Stars/мес, `subscription_period=2592000`, `provider_token=""`), что позволяет принимать оплаты без юрлица, эквайринга и стартовых вложений. Дополнительно продаётся разовый экспорт полной отфильтрованной базы за последние 30 дней за 100 Stars.

## 2. Воронка сбыта

1. **Источник бесплатного трафика:**
   - **Programmatic SEO (GitHub Pages):** Python-скрипт по расписанию (GitHub Actions) генерирует статические HTML-страницы под низкочастотные запросы по стекам и ролям (например, `/python-remote-contracts.html`, `/rust-b2b-gigs.html`) с `sitemap.xml` и перелинковкой.
   - **Публичный Telegram-канал:** тот же cron-скрипт каждые 3 часа публикует анонимизированные тизеры свежих заказов (стек, вилка бюджета, дедлайн, скрытые контакты) с inline-кнопкой перехода в бота.
2. **Точка захвата:** deep-link (`https://t.me/<BOT_USERNAME>?start=lead_<id>`) переводит пользователя с SEO-страницы или из публичного канала в Telegram-бота, который сразу выдаёт 1 бесплатный демо-лид и кнопку покупки полного доступа.
3. **Автооплата:** бот вызывает [`sendInvoice`](https://docs.aiogram.dev/en/v3.15.0/api/methods/send_invoice.html) / [`createInvoiceLink`](https://docs.aiogram.dev/en/latest/api/methods/create_invoice_link.html) с `currency="XTR"` и пустым `provider_token=""`, автоматически подтверждает `pre_checkout_query` (в пределах 10 секунд) и фиксирует `telegram_payment_charge_id` в SQLite.
4. **Автовыдача:** по событию `successful_payment` бот мгновенно генерирует одноразовую ссылку-приглашение (`create_chat_invite_link(member_limit=1)`) в приватный VIP-канал с полными контактами заказчиков и отправляет в чат актуальный файл `leads_latest.csv`.

## 3. Архитектура проекта

### Дерево файлов

```text
lead-radar/
├── .env.example                 # Шаблон секретов (BOT_TOKEN, CHANNEL_ID, VIP_CHANNEL_ID, WEBHOOK_URL)
├── .github/
│   └── workflows/
│       └── pipeline.yml         # Cron (каждые 3 ч): парсинг, постинг тизеров/VIP, сборка GitHub Pages, ping Render
├── requirements.txt             # Зависимости Python
├── render.yaml                  # Конфигурация бесплатного Web Service на Render
├── data/
│   ├── leads.db                 # SQLite-база (лиды, хэши дедупликации, оплаты)
│   └── leads_latest.csv         # Свежий срез лидов для автовыдачи
├── docs/                        # Выходная директория статического SEO-сайта для GitHub Pages
│   ├── index.html
│   └── sitemap.xml
├── src/
│   ├── config.py                # Валидация переменных окружения (pydantic-settings)
│   ├── db.py                    # Инициализация и CRUD-операции SQLite (aiosqlite)
│   ├── scraper.py               # Сбор, очистка, дедупликация и скоринг лидов (API/RSS)
│   ├── publisher.py             # Автопостинг тизеров в публичный канал и полных лидов в VIP-канал
│   ├── seo_builder.py           # Генерация HTML-страниц и sitemap.xml из SQLite (Jinja2)
│   ├── templates/
│   │   └── stack_page.html      # Шаблон SEO-страницы под конкретный стек
│   └── bot.py                   # FastAPI + aiogram 3 webhook-сервер (оплата Stars XTR и автовыдача)
└── tests/
    └── test_pipeline.py         # Юнит-тесты парсера, скоринга и генерации инвойса
```

## 4. Пошаговый чек-лист разработки (8 атомарных задач)

- [x] **Задача 1. Инициализация репозитория, окружения и зависимостей**
- [x] **Задача 2. Конфигурация и схема SQLite (`src/config.py`, `src/db.py`)**
- [x] **Задача 3. Скрипт парсинга, дедупликации и скоринга (`src/scraper.py`)**
- [x] **Задача 4. Генератор Programmatic SEO (`src/seo_builder.py`, `src/templates/stack_page.html`)**
- [x] **Задача 5. Автопостер в Telegram-каналы (`src/publisher.py`)**
- [x] **Задача 6. Webhook-бот оплаты Telegram Stars и автовыдачи (`src/bot.py`)**
- [x] **Задача 7. Автоматизация через GitHub Actions и GitHub Pages (`.github/workflows/pipeline.yml`)**
- [x] **Задача 8. Бесплатный деплой вебхук-бота на Render и регистрация вебхука**
