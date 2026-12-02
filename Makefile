.PHONY: install migrate test run up down logs

install:
	python -m pip install -r requirements.txt

migrate:
	alembic upgrade head

test:
	python -m pytest -v

run:
	uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

up:
	docker compose up --build -d

down:
	docker compose down

logs:
	docker compose logs -f app
