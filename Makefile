PY ?= python

.PHONY: install up test

install:
	$(PY) -m pip install -e ".[dev]"

up:            ## Redis only
	docker compose up -d --wait redis

test: up
	$(PY) -m pytest
