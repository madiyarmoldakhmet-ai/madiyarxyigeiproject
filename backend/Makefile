.PHONY: init deploy run

PYTHON := python3
VENV := .venv
PIP := $(VENV)/bin/pip
PY := $(VENV)/bin/python
UVICORN := $(VENV)/bin/uvicorn

init:
	@if [ ! -d "$(VENV)" ]; then $(PYTHON) -m venv $(VENV); fi
	@$(PIP) install -r requirements.txt
	@if [ ! -f .env ]; then cp .env.example .env; fi

deploy: init
	@$(PY) super_deploy.py

run: init
	@$(UVICORN) main:app --reload --reload-dir . --reload-exclude '.venv/*' --host 127.0.0.1 --port 8000
