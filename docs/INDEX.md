# Документация Botkin

## Начать

| Задача | Страница |
|---|---|
| Пользоваться ботом | [Руководство](user_guide/ru/README.md) |
| Запустить у себя | [self-hosting.md](self-hosting.md) |
| Внести изменение | [CONTRIBUTING.md](../CONTRIBUTING.md), [getting-started.md](getting-started.md) |
| Запустить тесты и понять, что они ловят | [testing.md](testing.md) |
| Понять, куда движется проект | [vision.md](architecture/vision.md), [ROADMAP.md](ROADMAP.md) |

## Как устроено

| Тема | Страница |
|---|---|
| Архитектура | [01_architecture.md](ai_context/01_architecture.md) |
| Источники данных | [02_data_sources.md](ai_context/02_data_sources.md) |
| Схема базы | [03_database_schema.md](ai_context/03_database_schema.md) |
| Рабочие процессы | [04_workflows.md](ai_context/04_workflows.md) |
| Путь данных здоровья | [06_health_data_pipeline.md](ai_context/06_health_data_pipeline.md) |
| ИИ-агент BotkinClaw | [botkinclaw.md](ai_context/botkinclaw.md) |
| Состояния диалога | [STATE_MANAGEMENT.md](architecture/STATE_MANAGEMENT.md) |
| Почему выбрано именно так | [Архитектурные решения](architecture/decisions/README.md) |

## Работа с данными

| Тема | Страница |
|---|---|
| Запись еды: контекст и формат | [05_food_logging_context.md](ai_context/05_food_logging_context.md), [PROMPT_FOR_CLAUDE_MEAL_FORMAT.md](PROMPT_FOR_CLAUDE_MEAL_FORMAT.md) |
| Формат медицинской базы | [kb-schema.md](operations/kb-schema.md), [лекарства](data_schemas/kb_medications.md) |
| Анализ данных пользователя | [DATA_ANALYSIS_PROTOCOL.md](DATA_ANALYSIS_PROTOCOL.md), [LONGEVITY_BENCHMARKS.md](LONGEVITY_BENCHMARKS.md) |
| Вход в Garmin | [GARMIN_AUTH_GUIDE.md](ai_context/GARMIN_AUTH_GUIDE.md) |
| Выгрузка из ЕМИАС | [emias_extraction_guide.md](emias_extraction_guide.md) |

## Сервер botkin.health

| Тема | Страница |
|---|---|
| Выкладка | [DEPLOYMENT.md](DEPLOYMENT.md), [RELEASING.md](RELEASING.md) |
| Сервер | [server.md](operations/server.md) |
| Копии и восстановление | [BACKUP_GUIDE.md](BACKUP_GUIDE.md) |
| Секреты | [secrets-and-tokens.md](operations/secrets-and-tokens.md) |
| Сайт | [landing/README.md](landing/README.md) |

## Исследования

Обзоры, замеры и сравнения с датами лежат в [`research/`](research/). Они описывают знания на дату в имени файла.

## Куда писать новое

| Что | Куда |
|---|---|
| Выбор подхода или отказ от него | `architecture/decisions/NNNN-<slug>.md`, строка в списке решений |
| Исследование или замер | `research/YYYY-MM-DD_<тема>.md` |
| Изменение планов | `ROADMAP.md` |
| Имена, ID, анализы, диагнозы | Никогда в репозиторий: [personal-data.md](operations/personal-data.md) |
