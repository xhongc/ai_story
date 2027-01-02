.PHONY: install test-backend lint-backend check-backend test-frontend lint-frontend build-frontend check

install:
	cd backend && uv sync --group dev || (cd .. && PKG_CONFIG_PATH=/opt/homebrew/opt/mysql/lib/pkgconfig uv sync --group dev)
	cd frontend && npm ci

test-backend:
	cd backend && uv run --frozen python scripts/run_unit_tests.py

lint-backend:
	uv run --frozen ruff check .

check-backend:
	cd backend && SQLITE_DB_PATH=/tmp/ai_story_check.sqlite3 uv run --frozen python manage.py check
	cd backend && SQLITE_DB_PATH=/tmp/ai_story_check.sqlite3 uv run --frozen python manage.py makemigrations --check --dry-run

test-frontend:
	cd frontend && npm test

lint-frontend:
	cd frontend && npm run lint

build-frontend:
	cd frontend && npm run build

check: lint-backend test-backend check-backend lint-frontend test-frontend build-frontend
