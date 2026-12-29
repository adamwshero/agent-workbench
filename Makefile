# The workbench's everyday commands: `make setup` once, then `make ui`.

PYTHON ?= python3.12
PORT ?= 8765
WORKBENCH := .venv/bin/workbench

.PHONY: help setup doctor login ui test

help:
	@echo "make setup   create .venv, install, write workbench.toml if it is missing, then check every prerequisite"
	@echo "make ui      log in to AWS SSO if your session expired, then open the workbench (PORT=$(PORT))"
	@echo "make doctor  check every prerequisite and name the fix for each one missing"
	@echo "make login   log in to AWS SSO for the aws_profile in workbench.toml"
	@echo "make test    run the tests"

setup: workbench.toml
	$(WORKBENCH) doctor

$(WORKBENCH): pyproject.toml
	$(PYTHON) -m venv .venv
	.venv/bin/pip install --quiet --disable-pip-version-check -e ".[dev]"
	@touch $(WORKBENCH)

# Only written when missing: an existing workbench.toml is yours to edit.
workbench.toml: | $(WORKBENCH)
	$(WORKBENCH) init

doctor: | $(WORKBENCH)
	$(WORKBENCH) doctor

login: workbench.toml
	$(WORKBENCH) login

ui: workbench.toml
	$(WORKBENCH) login
	$(WORKBENCH) ui --port $(PORT)

test: | $(WORKBENCH)
	.venv/bin/python -m pytest -q
