
# TT Gov Data Pipeline (Local-First OCR)

End-to-end pipeline to fetch Trinidad & Tobago government documents, extract text/tables, run local-first OCR (PaddleOCR → Tesseract → optional cloud fallback), normalize, filter, chunk, and export datasets for **DAPT**, **SFT**, and **Eval/metrics**.

---

## 📂 Folder Structure

- `requirements.txt` — Python dependencies (Unstructured, PaddleOCR, Tesseract, Camelot, etc.)  
- `constraints.txt` — Pinned dependency versions (use for reproducible installs).  
- `setup.sh` — One-shot setup script (system packages + venv + pip). Supports `--with_quality_extras`.  
- `Makefile` — Convenience commands to setup and run the pipeline.  
- `pipeline.py` — Main orchestrator (download → detect → OCR → normalize → filter → chunk → export).  
- `ingest.csv` — Input document list (sample provided with 5 Acts).  

Generated during runs:
- `data/` — Ledger and metrics.  
- `extracted/` — Raw OCR/text output.  
- `processed/` — Extracted tables, normalized text.  
- `chunks/` — Tokenized and chunked datasets.  
- `exports/` — Train/eval corpora (DAPT, SFT, eval sets).  
- `audit/` — Per-document OCR audit logs.  
- `reports/` — Report artifacts (if generated).  

---

## ⚙️ Setup Instructions

```bash
# Clone and enter repo
git clone <your-repo-url>.git
cd <your-repo>

# Make setup executable and run
chmod +x setup.sh

# Install with pinned dependencies (constraints.txt)
./setup.sh -c constraints.txt

# Or install with extras (fastText, Presidio, HF/torch for PPL)
./setup.sh --with_quality_extras -c constraints.txt

# Activate virtual environment (each session)
source .venv/bin/activate

# Verify environment
make env
````

---

## 🚀 Run Instructions

Prepare your `ingest.csv` with the following columns:

```
doc_id,source_url,doc_type,domain,year,publisher,license
finance_act_2020,https://.../a_2020-21.pdf,act,law,2020,Parliament of Trinidad and Tobago,Public domain (official publication)
```

Run pipeline:

```bash
# Default run (uses ingest.csv, 1000-token chunks, 10% held-out)
make run

# Custom parameters
make run INGEST=ingest.csv TARGET_TOKENS=1000 HELDOUT=0.1
```

Optional OCR/environment flags:

```bash
export ALLOW_CLOUD_OCR=false
export LOW_CONF_LINE=0.75
export LOW_CONF_AFTER_RETRY=0.60
export RASTER_DPI=300
make run
```

Other useful commands:

```bash
make check      # Verify imports and dependencies
make quickrun   # Lightweight test run
make clean      # Remove generated outputs
```

---

## ✨ Features

* **Local-first OCR**: PaddleOCR primary, Tesseract fallback, optional cloud OCR.
* **Flexible input formats**: PDF, DOCX, PPTX, HTML, CSV.
* **Normalization & filtering**: Deduplication, language checks, PII filtering (extras).
* **Chunking**: Token-based chunking for model training.
* **Exports**: Ready-to-use JSONL datasets for DAPT, SFT, and evaluation.
* **Audit & metrics**: Quality metrics, OCR confidence, and reproducibility reports.

---

## 📊 Outputs

* `data/ledger.csv` — Download ledger (source, checksum, status).
* `data/quality_metrics.json` — Quality stats (dedup/lang/ppl stubs).
* `extracted/text/{doc_id}.json` — Raw extracted text & OCR results.
* `processed/tables/{doc_id}/table_*.csv` — Extracted tables (Camelot).
* `chunks/...` — Tokenized text chunks.
* `exports/train_dapt.jsonl` — DAPT corpus (domain-adaptive pretraining).
* `exports/train_sft.jsonl` — SFT corpus (instruction pairs).
* `exports/eval_*.jsonl` — Evaluation sets (held-out docs).
* `audit/{doc_id}.json` — OCR audit (engine, confidence, retry).
* `reports/...` — Reports (if scripts are added).

---

## 🔄 Pipeline Flow

```text
           ┌───────────────┐
           │ ingest.csv     │
           │ (doc metadata) │
           └───────┬───────┘
                   │
                   ▼
          ┌───────────────────┐
          │ Download Sources   │
          │ (PDF/DOCX/HTML)    │
          └─────────┬─────────┘
                    │
                    ▼
          ┌───────────────────┐
          │ OCR Routing        │
          │ PaddleOCR → Tesser │
          │ act → Cloud (opt)  │
          └─────────┬─────────┘
                    │
                    ▼
          ┌───────────────────┐
          │ Normalize & Filter │
          │ (dedup, lang, PII) │
          └─────────┬─────────┘
                    │
                    ▼
          ┌───────────────────┐
          │ Chunking           │
          │ (token-based)      │
          └─────────┬─────────┘
                    │
                    ▼
        ┌──────────────────────────┐
        │ Exports                  │
        │ - DAPT (train_dapt.jsonl)│
        │ - SFT (train_sft.jsonl)  │
        │ - Eval (eval_*.jsonl)    │
        └──────────────────────────┘
```

---

## 🛠️ Troubleshooting

* **Missing Poppler**: Install `poppler-utils` (`pdftoppm` is required).
* **Tesseract not found**: Install `tesseract-ocr tesseract-ocr-eng`.
* **Camelot errors**: Ensure `ghostscript` and `libgl1` installed; try `flavor="stream"`.
* **Slow OCR**: Increase DPI only when needed; tune `LOW_CONF_LINE`.

---

## 📜 License

This repository wires together open-source tools (Apache/MIT).
Check individual tool licenses before redistribution of outputs.

```

---

