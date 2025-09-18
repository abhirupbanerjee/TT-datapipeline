# ======================================================================
# TT Gov Data Pipeline — Makefile (cleaned up, with timestamped logging)
# ======================================================================

SHELL := /bin/bash

# -------- Paths & Python --------
VENV_DIR     ?= .venv
PY           ?= $(VENV_DIR)/bin/python
PIP          ?= $(VENV_DIR)/bin/pip
REQ_FILE     ?= requirements.txt
CONSTRAINTS  ?= constraints.txt
INGEST       ?= ingest.csv
RUN_ARGS     ?=

# -------- Feature toggles (env-driven; override on the CLI) --------
export DISABLE_DEDUP   ?= false
export DISABLE_PPL     ?= false
export ALLOW_CLOUD_OCR ?= false
# PPL model options: gpt2 | distilgpt2 | sshleifer/tiny-gpt2
export PPL_MODEL_NAME  ?= distilgpt2

# -------- Logging --------
LOG_DIR      ?= logs
RUN_STAMP    := $(shell date +%Y%m%d_%H%M%S)
LOG_FILE     ?= $(LOG_DIR)/run-$(RUN_STAMP).log

# ======================================================================
# Phony targets
# ======================================================================
.PHONY: help setup deps venv run quickrun check clean clean-logs freeze

# ----------------------------------------------------------------------
# Help
# ----------------------------------------------------------------------
help:
	@echo "Usage:"
	@echo "  make setup         - create venv and install deps via setup.sh (preferred)"
	@echo "  make deps          - install deps here using pip (+constraints if present)"
	@echo "  make venv          - create .venv only"
	@echo "  make run           - run pipeline (INGEST=$(INGEST)) and tee logs to $(LOG_DIR)/"
	@echo "  make quickrun      - run pipeline without preflight checks"
	@echo "  make check         - import key libs to verify environment"
	@echo "  make freeze        - write fully-pinned constraints.txt from current venv"
	@echo "  make clean         - remove venv and build artifacts"
	@echo "  make clean-logs    - remove logs/*"

# ----------------------------------------------------------------------
# Virtualenv
# ----------------------------------------------------------------------
venv:
	@if [ ! -d "$(VENV_DIR)" ]; then \
		python3 -m venv "$(VENV_DIR)"; \
		"$(PY)" -m pip install --upgrade pip setuptools wheel; \
	fi

# ----------------------------------------------------------------------
# Setup via script (single source of truth)
# ----------------------------------------------------------------------
setup:
	@chmod +x ./setup.sh
	@./setup.sh

# ----------------------------------------------------------------------
# Install dependencies here (optional alternative to setup.sh)
#   - Honors constraints.txt if present
#   - Defaults to wheel-only installs to avoid source builds
# ----------------------------------------------------------------------
deps: venv
	@echo "[deps] Installing dependencies..."
	@if [ -f "$(CONSTRAINTS)" ]; then \
		echo "[deps] Using constraints: $(CONSTRAINTS)"; \
		"$(PIP)" install --only-binary=:all: -r "$(REQ_FILE)" -c "$(CONSTRAINTS)"; \
	else \
		"$(PIP)" install --only-binary=:all: -r "$(REQ_FILE)"; \
	fi

# ----------------------------------------------------------------------
# Run with preflight and timestamped logs
# ----------------------------------------------------------------------
run:
	@mkdir -p "$(LOG_DIR)"
	@{ \
		echo "Python: $$("$(PY)" -V)"; \
		echo "Checking key libs..."; \
		"$(PY)" - <<'PY' || exit 2; \
		import sys; \
		mods=["fitz","camelot","paddleocr","pdf2image","PIL"]; \
		missing=[]; \
		for m in mods: \
			try: __import__(m) \
			except Exception as e: missing.append((m,str(e))); \
		if missing: \
			print("Missing libs:", missing); sys.exit(2) \
		else: \
			print("Core libs OK") \
		PY \
				"$(PY)" pipeline.py --ingest "$(INGEST)" $(RUN_ARGS); \
			} 2>&1 | tee "$(LOG_FILE)"
			@ln -sf "$$(basename "$(LOG_FILE)")" "$(LOG_DIR)/latest.log"
			@echo "→ Logs saved to $(LOG_FILE)"
			@echo "→ Latest log symlink: $(LOG_DIR)/latest.log"

# ----------------------------------------------------------------------
# Quick run (no preflight), still logs to timestamped file
# ----------------------------------------------------------------------
quickrun:
	@mkdir -p "$(LOG_DIR)"
	@{ \
		"$(PY)" pipeline.py --ingest "$(INGEST)" $(RUN_ARGS); \
	} 2>&1 | tee "$(LOG_FILE)"
	@ln -sf "$$(basename "$(LOG_FILE)")" "$(LOG_DIR)/latest.log"
	@echo "→ Logs saved to $(LOG_FILE)"
	@echo "→ Latest log symlink: $(LOG_DIR)/latest.log"

# ----------------------------------------------------------------------
# Minimal import check (standalone)
# ----------------------------------------------------------------------
check:
	@echo "Python: $$("$(PY)" -V)"
	@printf '%s\n' \
		'mods=["fitz","camelot","paddleocr","pdf2image","PIL"]' \
		'ok=True' \
		'for m in mods:' \
		'    try:' \
		'        __import__(m)' \
		'        print(f"{m:>12}: OK")' \
		'    except Exception as e:' \
		'        ok=False' \
		'        print(f"{m:>12}: FAIL -> {e}")' \
		'raise SystemExit(0 if ok else 2)' \
	| "$(PY)" -



# ----------------------------------------------------------------------
# Freeze fully-resolved environment to constraints.txt
# ----------------------------------------------------------------------
freeze:
	@"$(PIP)" freeze > "$(CONSTRAINTS)"
	@echo "→ Wrote $(CONSTRAINTS)"

# ----------------------------------------------------------------------
# Clean targets
# ----------------------------------------------------------------------
clean:
	@rm -rf "$(VENV_DIR)" __pycache__ */__pycache__ build dist *.egg-info .pytest_cache
	@echo "→ Cleaned venv and build artifacts (logs preserved)."

clean-logs:
	@rm -rf "$(LOG_DIR)"
	@echo "→ Removed logs/"
