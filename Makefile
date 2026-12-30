# Everything here works in .venv or in an isolated Docker-in-Docker; nothing is installed on the computer.
PYTHON ?= python3
E2E_WORKERS ?= 4
UNIT_WORKERS ?= 6

PY := .venv/bin/python
# What to run can be narrowed: make e2e T="tests/e2e/test_rig.py -k reboot"
UNIT := $(or $(T),tests/unit)
E2E := $(or $(T),tests/e2e)

.PHONY: venv lock test test-sim lint e2e e2e-engines e2e-list e2e-clean

venv: .venv/.done

.venv/.done: requirements/dev.txt
	$(PYTHON) -m venv .venv
	$(PY) -m pip install -q --disable-pip-version-check --require-hashes --only-binary :all: -r requirements/dev.txt
	touch $@

lock: venv
	.venv/bin/uv pip compile -q --universal --python-version 3.12 --generate-hashes \
		requirements/dev.in -o requirements/dev.txt

test: venv
	$(PY) -m pytest -n $(UNIT_WORKERS) --dist=worksteal $(UNIT)

# Every fault at every point of an upgrade, and all pairs: about 40 minutes, with 5 processes at low priority.
test-sim: venv
	DEEP_SIM=all nice $(PY) -m pytest tests/unit/test_replace_sim.py

lint: venv
	.venv/bin/ruff check deep tests
	.venv/bin/mypy

e2e: venv
	DEEP_E2E=1 $(PY) -m pytest -n $(E2E_WORKERS) $(E2E)

# The oldest supported Docker, the usual one and the newest. Runs all three, even if one fails.
e2e-engines:
	@trap 'exit 130' INT TERM; failed=; \
	for engine in 25 28 29; do DEEP_E2E_ENGINE=$$engine $(MAKE) e2e || failed="$$failed $$engine"; done; \
	[ -z "$$failed" ] || { echo "Failed on Docker$$failed"; exit 1; }

# What the tests have on this computer's Docker now.
e2e-list: venv
	$(PY) -m tests.e2e.rig list

# Removes all of it, the build cache and Deep's images included. The docker:*-dind images themselves stay: they can't carry
# our label, and may have been there before.
e2e-clean: venv
	$(PY) -m tests.e2e.rig clean
