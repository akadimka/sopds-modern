# SOPDS-MODERN

Домашняя библиотека электронных книг: OPDS-каталог для читалок, сайт для
чтения и поиска, Telegram-бот — и инструмент, который раскладывает FB2-файлы
по авторам, сериям и жанрам и собирает многотомные серии в один файл.

Основан на [SimpleOPDS Catalog](https://github.com/mitshel/sopds) Дмитрия
Шелепнева (неактивен с 2019 года) и форке SOPDS-MODERN Валерия Ильичёва;
с тех пор переработан почти целиком.

## Возможности

- **Каталог** — OPDS 1.2 для читалок (KOReader, Moon+ Reader, FBReader…) и
  сайт `/web/`: каталоги, авторы, серии, жанры, поиск с подсказками, книжная
  полка, читалка FB2 в браузере (в том числе без сети, как приложение PWA),
  отзывы и оценки, новости, рейтинги с внешних сайтов.
- **Выдача книг** — FB2, FB2.ZIP, конвертация в EPUB/MOBI/AZW3 (Calibre
  `ebook-convert`); лимит книг на пользователя в сутки и в месяц.
- **Несколько пользователей** — у каждого своя библиотека; можно открыть её
  всем или отдельным людям. Две роли: пользователь и суперпользователь.
- **Безопасность** — второй фактор (приложение-аутентификатор или код в
  Telegram), пароли для читалок, лимит устройств, блокировка перебора,
  журнал действий, режим «На реконструкции».
- **Telegram** — бот для поиска и получения книг, канал новинок, оповещения
  суперпользователю.
- **fb2parser** (`/fb2parser/`) — определение автора, серии, номера тома и
  жанра по папкам, имени файла и метаданным (6 проходов), проверка в таблице,
  синхронизация в библиотеку, компиляция серий в один файл, поиск дублей и
  битых файлов, автосинхронизация папки наблюдения по расписанию.

## Стек

Python 3.13, Django 5.2, SQLite (WAL) или PostgreSQL, gunicorn + whitenoise,
htmx и Foundation 6 на фронте; зависимости — `uv`.

## Установка и обновление

Пошагово для Debian/Ubuntu (systemd, Apache, HTTPS, Telegram,
автосинхронизация) — [DEPLOY.md](DEPLOY.md). Telegram-бот —
[docs/telegram-setup.md](docs/telegram-setup.md).

Локально для разработки:

```bash
uv sync
cd src
python manage.py migrate
python compile_messages.py
python manage.py createsuperuser
python manage.py runserver
```

## Разработка

- Правила проекта — [CLAUDE.md](CLAUDE.md) и
  [CONTRIBUTING.md](CONTRIBUTING.md); стиль кода —
  [CONVENTIONS.md](CONVENTIONS.md).
- Тесты: `python -m pytest` (весь набор), слои — `-m unit`,
  `-m integration`, `-m acceptance`. Проверка стиля: `ruff check .`
- Решения по функциям — `docs/*-design.md`; качество разбора библиотеки и
  указатель багов — [docs/quality-roadmap.md](docs/quality-roadmap.md).
- История версий — [CHANGELOG.md](CHANGELOG.md).

## Лицензия

GNU GPL v3 — [LICENSE](LICENSE) (русский перевод — [License_RUS](License_RUS)).
