.PHONY: install migrate test lint smoke up down logs

install:
	python -m pip install -r requirements.txt

migrate:
	alembic upgrade head

test:
	python -m pytest --cov=app --cov-report=term-missing -v

lint:
	python -m ruff check app tests scripts
	python -m mypy app

smoke:
	python scripts/smoke_phase2.py

up:
	docker compose up --build -d

down:
	docker compose down

logs:
	docker compose logs -f app
