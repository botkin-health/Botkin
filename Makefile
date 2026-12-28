# Разработка Botkin. `make` без аргументов показывает список команд.
PY := $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3)
COMPOSE := docker compose

.DEFAULT_GOAL := help
.PHONY: help check lint format test up down logs db-shell reset

help: ## Показать команды
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  make %-10s %s\n", $$1, $$2}'

check: lint test ## Линтер и тесты, как в CI

lint: ## Проверить код линтером
	$(PY) -m ruff check .
	$(PY) -m ruff format --check .

format: ## Исправить форматирование
	$(PY) -m ruff check --fix .
	$(PY) -m ruff format .

test: ## Тесты без сети, ключей и базы
	PYTHONPATH=. $(PY) -m pytest tests -q --ignore=tests/integration --ignore=tests/test_nutrition_parsing.py

up: ## Собрать и запустить бота с базой (нужен .env)
	$(COMPOSE) up -d --build

down: ## Остановить, данные сохраняются
	$(COMPOSE) down

logs: ## Логи бота
	$(COMPOSE) logs -f bot

db-shell: ## Открыть psql
	$(COMPOSE) exec postgres psql -U healthvault -d healthvault

reset: ## Удалить локальную базу и файлы бота (спросит подтверждение)
	@read -p "Удалить все локальные данные Botkin? Введи yes: " a && [ "$$a" = yes ]
	$(COMPOSE) down -v
