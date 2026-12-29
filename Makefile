.PHONY: install lint typecheck security test docker-build docker-run

install:
	python -m pip install ".[dev]"

lint:
	python -m ruff check .

typecheck:
	python -m mypy shaking_poster

security:
	python -m bandit -r shaking_poster

test:
	python -m pytest --cov --cov-fail-under=80

docker-build:
	docker build -t mayberry4477/yurefyi-agent:dev .

docker-run:
	docker compose up -d
