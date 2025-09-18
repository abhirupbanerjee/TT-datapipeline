#!/usr/bin/env bash
set -euo pipefail

# ==========================================
# TT Gov Data Pipeline — Setup Script (rev 2025-09-17)
# - Creates isolated venv
# - Enforces wheel-only installs to avoid surprise source builds (e.g., PyMuPDF/SWIG)
# - Optional: install "quality extras" (LID/PII/PPL stack)
# - Provides OS-specific system dependency hints (no sudo by default)
# ==========================================

# ---- Flags ---------------------------------------------------------------
WITH_QUALITY_EXTRAS=false
ALLOW_SOURCE_BUILD=false   # set true to allow pip to compile from source (NOT recommended)

usage() {
  cat <<'EOF'
Usage: ./setup.sh [--with_quality_extras] [--allow_source_build]

  --with_quality_extras   Install optional packages for quality gates:
                          fastText (LID), Presidio (PII), Transformers+Torch (PPL)
  --allow_source_build    Permit pip to compile from source if a wheel isn't available.
                          Default is wheel-only (safer for teams; avoids SWIG, etc.)

This script does NOT run sudo. See the printed OS hints if system packages are missing.
EOF
}

while [[ ${1:-} =~ ^- ]]; do
  case "$1" in
    --with_quality_extras) WITH_QUALITY_EXTRAS=true ;;
    --allow_source_build)  ALLOW_SOURCE_BUILD=true  ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1"; usage; exit 1 ;;
  esac
  shift || true
done

# ---- Environment checks --------------------------------------------------
if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 is required."; exit 1
fi

PYV=$(python3 -c 'import sys; print("%d.%d"%sys.version_info[:2])')
echo "[INFO] Python version: ${PYV}"

# Detect OS for guidance messages
OS_ID="unknown"; OS_PRETTY="unknown"; OS_LIKE=""
if [[ -f /etc/os-release ]]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  OS_ID=${ID:-unknown}
  OS_PRETTY=${PRETTY_NAME:-unknown}
  OS_LIKE=${ID_LIKE:-}
fi

echo "[INFO] OS: ${OS_PRETTY} (id=${OS_ID} like=${OS_LIKE})"

# ---- Recommend system packages (no sudo here) ----------------------------
# Tesseract / Poppler / Ghostscript / libmagic are needed by OCR & PDF tools.
cat <<'SYS'
[HINT] If you haven't already, install these system packages (one-time):
  Debian/Ubuntu/Mint:
    sudo apt update && sudo apt install -y \
      tesseract-ocr poppler-utils ghostscript file \
      libjpeg-dev zlib1g-dev libopenjp2-7 libtiff5 libmagic1

  Fedora/RHEL:
    sudo dnf install -y tesseract poppler-utils ghostscript file \
      libjpeg-turbo-devel zlib-devel openjpeg2 libtiff libmagic

  Arch:
    sudo pacman -S --needed tesseract poppler ghostscript file \
      libjpeg-turbo zlib openjpeg2 libtiff libmagic

[NOTE] We DO NOT install SWIG by default because we use wheel-only installs.
       If you pass --allow_source_build, you may also need: swig build-essential
SYS

# ---- Python venv ---------------------------------------------------------
if [[ -d .venv ]]; then
  echo "[INFO] Removing existing .venv to ensure a clean, reproducible setup..."
  rm -rf .venv
fi

python3 -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate

python -m pip install --upgrade pip setuptools wheel

# ---- Guard common pitfalls (PyMuPDF wheels) ------------------------------
# We pre-install a wheel-backed PyMuPDF to avoid SWIG builds regardless of project pins.
# If your requirements pin a conflicting older version, pip will later resolve accordingly
# but still prefer wheels. To force a specific floor, adjust the version below.
if [[ "${ALLOW_SOURCE_BUILD}" == "false" ]]; then
  echo "[INFO] Pre-installing PyMuPDF (wheel-only) to avoid source builds..."
  # 1.26.x provides manylinux wheels for Python 3.12+
  python -m pip install --only-binary=:all: "PyMuPDF>=1.26,<2" || {
    echo "[WARN] Could not install a PyMuPDF wheel. You may need to relax version constraints "
    echo "       or enable --allow_source_build (requires swig)."
  }
fi

# ---- Install project requirements ---------------------------------------
PIP_FLAGS=()
if [[ "${ALLOW_SOURCE_BUILD}" == "false" ]]; then
  PIP_FLAGS+=("--only-binary=:all:")
fi

echo "[INFO] Installing core Python requirements (requirements.txt)"

if [[ "${ALLOW_SOURCE_BUILD}" == "false" ]]; then
  python -m pip install "${PIP_FLAGS[@]}" --no-binary=langid -r requirements.txt
else
  python -m pip install -r requirements.txt
fi


# ---- Optional: Quality extras -------------------------------------------
if [[ "${WITH_QUALITY_EXTRAS}" == "true" ]]; then
  echo "[INFO] Installing quality extras (fastText/Presidio/Transformers/Torch)"
  # Torch wheels are large; let pip pick the right whl for the platform.
  EXTRAS=(
    fasttext-wheel  # prebuilt wheel variant; falls back to fasttext if unavailable
    presidio-analyzer presidio-anonymizer
    transformers sentencepiece huggingface-hub
    torch --extra-index-url https://download.pytorch.org/whl/cpu
  )
  # shellcheck disable=SC2068
  python -m pip install ${EXTRAS[@]}
fi

# ---- Smoke tests ---------------------------------------------------------
python - <<'PY'
print("[SMOKE] Import sanity checks...")
ok=True
for mod in [
  'unstructured', 'PIL', 'paddleocr', 'camelot', 'pdf2image', 'fitz'
]:
  try:
    __import__(mod)
  except Exception as e:
    ok=False; print(f"  - {mod}: FAIL -> {e}")
  else:
    print(f"  - {mod}: OK")
print("[RESULT] Core stack:", "OK" if ok else "Issues detected")
PY

if [[ "${WITH_QUALITY_EXTRAS}" == "true" ]]; then
python - <<'PY'
print("[SMOKE] Quality extras checks...")
ok=True
for mod in ['fasttext','presidio_analyzer','presidio_anonymizer','transformers','torch','sentencepiece','huggingface_hub']:
  try:
    __import__(mod)
  except Exception as e:
    ok=False; print(f"  - {mod}: FAIL -> {e}")
  else:
    print(f"  - {mod}: OK")
print("[RESULT] Quality extras:", "OK" if ok else "Issues detected")
PY
fi

# ---- Done ---------------------------------------------------------------
echo "\n=== Setup complete ==="
echo "Activate your env with:  source .venv/bin/activate"
echo "Run the pipeline with:   make run INGEST=ingest.csv"
