# Разработка Botkin. `make` без аргументов показывает список команд.
PY := $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3)
COMPOSE := docker compose

.DEFAULT_GOAL := help
.PHONY: help check lint format test test-db up down logs db-shell reset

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
	PYTHONPATH=. $(PY) -m pytest tests -q

test-db: ## Тесты с базой: integration и e2e (нужен Docker)
	@docker run -d --rm --name botkin-test-pg -p 127.0.0.1:55433:5432 -e POSTGRES_USER=healthvault \
		-e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=healthvault postgres:15 >/dev/null
	@trap 'docker stop botkin-test-pg >/dev/null' EXIT; \
	until docker exec botkin-test-pg pg_isready -q -h 127.0.0.1 -U healthvault; do sleep 0.5; done; \
	PYTHONPATH=. TEST_POSTGRES_URL=postgresql://healthvault:postgres@localhost:55433/healthvault \
		$(PY) -m pytest tests/integration tests/e2e -q -m "integration or e2e"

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
