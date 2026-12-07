PY ?= .venv/Scripts/python.exe
ifeq ($(OS),)
PY := .venv/bin/python
endif

.PHONY: install test lint demo serve seed scenarios bench docker-check verify

install:
	python -m venv .venv
	$(PY) -m pip install --upgrade pip
	$(PY) -m pip install -e ".[dev]"

test:
	PYTHONPATH=src:tests $(PY) -m pytest tests -q

lint:
	$(PY) -m pyflakes src tests scripts

demo:
	PYTHONPATH=src $(PY) -m gantry.cli demo --port 8080 --upstream-port 8099

serve:
	PYTHONPATH=src $(PY) -m gantry.cli serve --port 8080

seed:
	PYTHONPATH=src $(PY) -m gantry.cli seed --demo-url http://127.0.0.1:8099

scenarios:
	PYTHONPATH=src $(PY) scripts/scenarios.py

bench:
	$(PY) scripts/bench.py

verify:
	PYTHONPATH=src $(PY) -m gantry.cli verify

docker-check:
	$(PY) -c "import yaml,sys; yaml.safe_load(open('docker-compose.yml')); print('compose YAML 结构合法')"
