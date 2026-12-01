# Как вносить изменения

Подробные правила проекта (видимость книг, журнал действий, безопасность
учётной записи, i18n, выпуски) — в [CLAUDE.md](CLAUDE.md); стиль кода — в
[CONVENTIONS.md](CONVENTIONS.md). Здесь — короткая выжимка.

## Ветка и коммиты

- Работа идёт в `master`; перед отправкой — `git fetch origin` и проверка
  расхождения, слияние — `git merge`, не rebase.
- Стейджить конкретные файлы, не `git add -A`. `src/fb2_data/settings/
  config.json` — только локальный, никогда не коммитить.
- Сообщение коммита — [Conventional Commits](https://www.conventionalcommits.org/),
  тип обязателен (по нему считается номер версии):

  | Тип | Когда | Версия |
  |---|---|---|
  | `feat!:` / `fix!:` / строка `BREAKING:` | обновление требует ручных действий на сервере | X |
  | `feat:` | новая видимая возможность | YY |
  | `fix:`, `security:`, `perf:`, `data:` | исправление; `data:` — общие данные (`genres.xml`, `app_settings.json`) | ZZZ |
  | `docs:`, `test:`, `ci:`, `chore:`, `style:`, `refactor:` | без видимого эффекта | не меняет |

- Один коммит — одно логическое изменение.

## Перед коммитом

```bash
ruff check .
python -m pytest            # весь набор; слои: -m unit / -m integration / -m acceptance
python src/compile_messages.py   # если менялись переводы
```

- Исправление — с тестом, который падает без него.
- Новый UI-текст — в `{% trans %}` и перевод в `locale/ru/.../django.po`.
- Разобранный случай разбора библиотеки (regen_csv / fb2_compiler) —
  регрессионный тест по `tests/integration/fb2parser_core/README.md` и строка
  в указатель `docs/quality-roadmap.md`.

## Выпуск

`python scripts/version.py next` → `release` → коммит выпуска → `tag` →
`git push origin master` и тег; затем обновление сервера (DEPLOY.md,
«Обновление»). Подробно — CLAUDE.md, «Версии и выпуски».
