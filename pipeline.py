#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
TT Gov Data Pipeline — Local-first OCR routing (PaddleOCR → Tesseract → optional cloud),
with Unstructured for digital text and Camelot for tables.

Flow:
  ingest.csv -> download -> page-type detect -> preprocess -> OCR routing ->
  normalize & merge -> quality gates -> chunk -> exports (DAPT/SFT/Eval) + audit

NOTE: Quality filters (LID/PII/PPL) remain simple stubs; swap in fastText/Presidio/Wayra later.
"""

import argparse
import csv
import hashlib
import io
import json
import mimetypes
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from tqdm import tqdm

# --------- third-party parsers / OCR ---------
import pdfplumber
import camelot
from unstructured.partition.pdf import partition_pdf
from unstructured.partition.html import partition_html
from unstructured.partition.docx import partition_docx
from unstructured.partition.pptx import partition_pptx
from unstructured.partition.csv import partition_csv

# === Quality extras ===
import glob
from statistics import mean

# Quiet Paddle runtime logs (0=all, 1=warning, 2=error, 3=fatal)
os.environ.setdefault("FLAGS_minloglevel", "2")

# fastText (optional) and fallback langid
try:
    import fasttext
    HAVE_FASTTEXT = True
except Exception:
    HAVE_FASTTEXT = False

try:
    import langid
    HAVE_LANGID = True
except Exception:
    HAVE_LANGID = False

# Presidio (PII)
try:
    from presidio_analyzer import AnalyzerEngine
    from presidio_anonymizer import AnonymizerEngine
    HAVE_PRESIDIO = True
except Exception:
    HAVE_PRESIDIO = False

# Transformers (PPL)
try:
    import torch
    from transformers import AutoTokenizer, AutoModelForCausalLM
    HAVE_TRANSFORMERS = True
except Exception:
    HAVE_TRANSFORMERS = False

# OCR routing deps (optional but recommended)
# PaddleOCR presence flag (2.7.x path)
try:
    from paddleocr import PaddleOCR  # import just to probe availability
    HAVE_PADDLE = True
except Exception:
    HAVE_PADDLE = False

try:
    import pytesseract
    from PIL import Image
    import numpy as np
    import cv2
    HAVE_TESSERACT = True
except Exception:
    HAVE_TESSERACT = False

try:
    from pdf2image import convert_from_path
    HAVE_PDF2IMG = True
except Exception:
    HAVE_PDF2IMG = False

# -------------------------
# CONFIG (env-driven toggles)
# -------------------------

def _as_bool(x: str) -> bool:
    return str(x).strip().lower() in {"1", "true", "yes", "on"}

# Allow enabling cloud OCR via env (default off; requires explicit approval)
ALLOW_CLOUD_OCR = _as_bool(os.environ.get("ALLOW_CLOUD_OCR", ""))

PADDLE_MODEL = os.environ.get("PADDLE_MODEL", "en")  # paddleocr uses lang code
TESSERACT_FLAGS = os.environ.get("TESSERACT_FLAGS", "--oem 1 --psm 6 -l eng")
LOW_CONF_LINE = float(os.environ.get("LOW_CONF_LINE", "0.75"))
LOW_CONF_AFTER_RETRY = float(os.environ.get("LOW_CONF_AFTER_RETRY", "0.60"))
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "50"))
MAX_PAGES_PER_FILE = int(os.environ.get("MAX_PAGES_PER_FILE", "1000"))
REDACT_PII_FOR_CLOUD = _as_bool(os.environ.get("REDACT_PII_FOR_CLOUD", "1"))
RASTER_DPI = int(os.environ.get("RASTER_DPI", "300"))

# === Quality extras config ===
FASTTEXT_MODEL_PATH = os.environ.get(
    "FASTTEXT_MODEL_PATH",
    os.path.expanduser("~/.cache/fasttext/lid.176.ftz")
)

# PPL toggles:
# - If PPL_MODEL_NAME is blank → PPL disabled
# - Or DISABLE_PPL=1 → disabled
PPL_MODEL_NAME = os.environ.get("PPL_MODEL_NAME", "gpt2").strip()
DISABLE_PPL = _as_bool(os.environ.get("DISABLE_PPL", "")) or (PPL_MODEL_NAME == "")
PPL_MAX_TOKENS = int(os.environ.get("PPL_MAX_TOKENS", "512"))
PPL_THRESHOLD = float(os.environ.get("PPL_THRESHOLD", "800"))  # drop if perplexity > threshold

# Dedup toggle
DISABLE_DEDUP = _as_bool(os.environ.get("DISABLE_DEDUP", ""))

PII_ENTITIES = os.environ.get(
    "PII_ENTITIES",
    "PERSON,PHONE_NUMBER,EMAIL,NRP,CREDIT_CARD,IP_ADDRESS,IBAN,US_SSN"
).split(",")

# -------------------------
# Paths
# -------------------------
ROOT = Path(".")
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
EXTRACT_DIR = ROOT / "extracted"
PROC_DIR = ROOT / "processed"
FILTER_DIR = PROC_DIR / "filtered"
TABLE_DIR = PROC_DIR / "tables"
CHUNK_DIR = ROOT / "chunks"
EXPORT_DIR = ROOT / "exports"
REPORT_DIR = ROOT / "reports"
AUDIT_DIR = ROOT / "audit"

LEDGER_CSV = DATA_DIR / "ledger.csv"
QUALITY_JSON = DATA_DIR / "quality_metrics.json"

# -------------------------
# Utils
# -------------------------
def ensure_dirs():
    for p in [
        DATA_DIR, RAW_DIR, EXTRACT_DIR, PROC_DIR, FILTER_DIR,
        TABLE_DIR, CHUNK_DIR, EXPORT_DIR, REPORT_DIR, AUDIT_DIR
    ]:
        p.mkdir(parents=True, exist_ok=True)

def write_jsonl(path: Path, records: Iterable[Dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

def read_csv_dicts(path: Path) -> List[Dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))

def append_csv_row(path: Path, row: Dict[str, str], header: List[str]):
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=header)
        if write_header:
            w.writeheader()
        w.writerow(row)

def approx_token_count(text: str) -> int:
    words = len(re.findall(r"\w+", text))
    return max(1, int(words * 0.75))

def sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")

# -------------------------
# Lazy initializers - fastText
# -------------------------
_ft_model = None
def get_fasttext_model():
    global _ft_model
    if _ft_model is None and HAVE_FASTTEXT and os.path.exists(FASTTEXT_MODEL_PATH):
        _ft_model = fasttext.load_model(FASTTEXT_MODEL_PATH)
    return _ft_model

# -------------------------
# Lazy initializers - Presidio
# -------------------------
_presidio_analyzer = None
_presidio_anonymizer = None

def get_presidio():
    global _presidio_analyzer, _presidio_anonymizer
    if _presidio_analyzer is None and HAVE_PRESIDIO:
        try:
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            nlp_conf = {
                "nlp_engine_name": "spacy",
                "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
            }
            provider = NlpEngineProvider(nlp_configuration=nlp_conf)
            nlp_engine = provider.create_engine()
            _presidio_analyzer = AnalyzerEngine(nlp_engine=nlp_engine)
            from presidio_anonymizer import AnonymizerEngine
            _presidio_anonymizer = AnonymizerEngine()
        except Exception:
            _presidio_analyzer, _presidio_anonymizer = None, None
    return _presidio_analyzer, _presidio_anonymizer

# -------------------------
# Lazy initializers - PPL
# -------------------------

_ppl_tok = None
_ppl_model = None

def get_ppl_model():
    """Return (tokenizer, model) or (None, None) if disabled/unavailable."""
    global _ppl_tok, _ppl_model
    if DISABLE_PPL or not HAVE_TRANSFORMERS or not PPL_MODEL_NAME:
        return None, None
    if _ppl_tok is None and _ppl_model is None:
        try:
            _ppl_tok = AutoTokenizer.from_pretrained(PPL_MODEL_NAME)
            _ppl_model = AutoModelForCausalLM.from_pretrained(PPL_MODEL_NAME)
            _ppl_model.eval()
            print(f"[PPL] Loaded '{PPL_MODEL_NAME}' (vocab={getattr(_ppl_tok, 'vocab_size', 'n/a')})")
        except Exception as e:
            print(f"[ppl] Disabled (load failed for '{PPL_MODEL_NAME}'): {e}", file=sys.stderr)
            return None, None
    return _ppl_tok, _ppl_model


# -------------------------
# Data model
# -------------------------
@dataclass
class DocMeta:
    doc_id: str
    source_url: str
    doc_type: str
    domain: str
    year: str
    publisher: str
    sha1: str = ""
    raw_path: str = ""
    status: str = "pending"

# -------------------------
# Robust downloader
# -------------------------
def build_requests_session() -> requests.Session:
    s = requests.Session()
    retries = Retry(
        total=5, connect=5, read=5,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "HEAD"]),
        raise_on_status=False
    )
    s.headers.update({"User-Agent": "TT-Gov-DataPipeline/1.0"})
    s.mount("http://", HTTPAdapter(max_retries=retries))
    s.mount("https://", HTTPAdapter(max_retries=retries))
    return s

def infer_extension(url: str, content_type: Optional[str]) -> str:
    if content_type:
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip())
        if ext:
            return ext
    path = urlparse(url).path
    _, _, tail = path.rpartition("/")
    ext = os.path.splitext(tail)[1]
    return ext.lower() if ext else ".bin"

def download_file(url: str, dest_path: Path, timeout: int = 120) -> Tuple[bool, Optional[str], Optional[str], Path]:
    session = build_requests_session()
    try:
        with session.get(url, timeout=timeout, stream=True, allow_redirects=True, verify=True) as r:
            r.raise_for_status()
            ctype = r.headers.get("Content-Type", None)
            final_path = dest_path if dest_path.suffix else dest_path.with_suffix(infer_extension(url, ctype))
            final_path.parent.mkdir(parents=True, exist_ok=True)
            sha = hashlib.sha1()
            with open(final_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if not chunk: continue
                    sha.update(chunk); f.write(chunk)
            return True, sha.hexdigest(), ctype, final_path
    except Exception as e:
        print(f"[download_file] ERROR {url}: {e}", file=sys.stderr)
        return False, None, None, dest_path

LEDGER_HEADER = [
    "doc_id","source_url","publisher","doc_type","domain","year",
    "sha1","path","license","pages","tokens_est","status"
]

def stage_one_download(ingest_csv: Path) -> List[DocMeta]:
    rows = read_csv_dicts(ingest_csv)
    metas: List[DocMeta] = []
    for r in rows:
        doc_id = sanitize_filename(r["doc_id"])
        source_url = r["source_url"].strip()
        doc_type = sanitize_filename(r.get("doc_type", "unknown") or "unknown")
        domain = r.get("domain", "")
        year = sanitize_filename(r.get("year", "unknown") or "unknown")
        publisher = r.get("publisher", "")
        license_txt = r.get("license", "")
        provisional = RAW_DIR / doc_type / year / doc_id
        ok, sha, ctype, final_path = download_file(source_url, provisional)
        meta = DocMeta(doc_id, source_url, doc_type, domain, year, publisher, sha or "", str(final_path), "downloaded" if ok else "failed")
        append_csv_row(
            LEDGER_CSV,
            {"doc_id": meta.doc_id, "source_url": meta.source_url, "publisher": meta.publisher,
             "doc_type": meta.doc_type, "domain": meta.domain, "year": meta.year, "sha1": meta.sha1,
             "path": meta.raw_path, "license": license_txt, "pages": "", "tokens_est": "", "status": meta.status},
            LEDGER_HEADER,
        )
        if ok: metas.append(meta)
        else: print(f"[stage_one_download] WARN failed {doc_id}")
        time.sleep(0.3)
    return metas

# -------------------------
# Digital text layer detect
# -------------------------
def pdf_has_text_layer(pdf_path: Path, sample_pages: int = 5) -> Tuple[bool, List[bool]]:
    """Return (doc_has_text, page_has_text[]) using first N pages + best effort all."""
    page_text = []
    has_any = False
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            for i, page in enumerate(pdf.pages):
                txt = (page.extract_text() or "").strip()
                has = len(txt) > 50
                page_text.append(has)
                has_any = has_any or has
    except Exception:
        return False, []
    return has_any, page_text

# -------------------------
# OCR Preprocess (OpenCV)
# -------------------------
def preprocess_for_ocr(img: "np.ndarray") -> Tuple["np.ndarray", Dict]:
    info = {"deskew_deg": 0.0, "binarized": False, "upscaled": False}
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    # simple denoise
    g = cv2.fastNlMeansDenoising(g, h=10)
    # adaptive threshold
    th = cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                               cv2.THRESH_BINARY, 31, 10)
    info["binarized"] = True
    # naive skew estimate via moments (very rough)
    m = cv2.moments(th)
    if abs(m["mu02"]) > 1e-3:
        angle = 0.0  # (placeholder for robust skew)
    else:
        angle = 0.0
    info["deskew_deg"] = round(angle, 2)
    # ensure min width ~2000 px
    h, w = th.shape[:2]
    if w < 2000:
        scale = 2000.0 / w
        th = cv2.resize(th, None, fx=scale, fy=scale, interpolation=cv2.INTER_LANCZOS4)
        info["upscaled"] = True
    return th, info

# -------------------------
# OCR routing (Paddle → Tesseract → Cloud stub)
# -------------------------
# Stable for paddleocr 2.7.x
_paddle_singleton = None
def get_paddle():
    global _paddle_singleton
    if _paddle_singleton is None:
        _paddle_singleton = PaddleOCR(
            use_angle_cls=True,  # 2.7 supports this
            lang=PADDLE_MODEL
        )
    return _paddle_singleton

def paddle_ocr_text_and_conf(img_bgr: "np.ndarray") -> Tuple[str, float, List[Dict]]:
    ocr = get_paddle()
    if not ocr:
        return "", 0.0, []
    res = ocr.ocr(img_bgr, cls=True)
    lines, boxes = [], []
    confs = []
    for page in res:
        for box, (txt, conf) in page:
            lines.append(txt)
            confs.append(float(conf) if conf is not None else 0.0)
            boxes.append({"bbox": [float(x) for x in sum(box, [])], "text": txt, "conf": float(conf or 0.0)})
    avg_conf = (sum(confs) / max(1, len(confs))) if confs else 0.0
    return "\n".join(lines).strip(), avg_conf, boxes

def tesseract_ocr_text(img_bin: "np.ndarray") -> str:
    if not HAVE_TESSERACT:
        return ""
    cfg = TESSERACT_FLAGS
    txt = pytesseract.image_to_string(Image.fromarray(img_bin), config=cfg)
    return (txt or "").strip()

def redact_for_cloud(txt: str) -> str:
    if not REDACT_PII_FOR_CLOUD:
        return txt
    txt = re.sub(r"\b\d{7,}\b", "[NUM_MASKED]", txt)
    txt = re.sub(r"\b[0-9]{2,4}[-/][0-9]{1,2}[-/][0-9]{2,4}\b", "[DATE_MASKED]", txt)
    txt = re.sub(r"\b(\+?1?[\s-]?\(?\d{3}\)?[\s-]?\d{3}[\s-]?\d{4})\b", "[PHONE_MASKED]", txt)
    return txt

def cloud_ocr_stub(img_bin: "np.ndarray") -> Tuple[str, float, List[Dict], str]:
    """Placeholder for cloud OCR (e.g., Mistral OCR) — returns low conf with note."""
    txt = "[CLOUD_OCR_NOT_ENABLED]"
    return txt, 0.0, [], "cloud_stub"

def rasterize_pdf_page(pdf_path: Path, page_index: int, dpi: int = RASTER_DPI) -> Optional["np.ndarray"]:
    if not HAVE_PDF2IMG:
        return None
    try:
        imgs = convert_from_path(str(pdf_path), dpi=dpi, first_page=page_index+1, last_page=page_index+1)
        if not imgs:
            return None
        pil = imgs[0].convert("RGB")
        return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
    except Exception as e:
        print(f"[rasterize] WARN page {page_index+1}: {e}")
        return None

# -------------------------
# Elements → blocks
# -------------------------
def _elements_to_blocks(meta: DocMeta, elements) -> List[Dict]:
    blocks = []
    for el in elements:
        text = (getattr(el, "text", "") or "").strip()
        if not text:
            continue
        page = None
        try:
            md = getattr(el, "metadata", None)
            page = md.page_number if md else None
        except Exception:
            page = None
        etype = getattr(el, "category", None) or el.__class__.__name__
        blocks.append({
            "doc_id": meta.doc_id,
            "page": page,
            "type": etype,
            "text": text,
            "meta": {"source": meta.publisher, "doc_type": meta.doc_type, "year": meta.year}
        })
    return blocks

# -------------------------
# Extraction: PDFs (page-level routing) / other formats via Unstructured
# -------------------------
def extract_text_blocks(meta: DocMeta) -> List[Dict]:
    src = Path(meta.raw_path)
    ext = src.suffix.lower()

    # Non-PDFs: use Unstructured loaders
    if ext in [".html", ".htm"]:
        return _elements_to_blocks(meta, partition_html(filename=str(src)))
    if ext == ".csv":
        return _elements_to_blocks(meta, partition_csv(filename=str(src)))
    if ext == ".docx":
        return _elements_to_blocks(meta, partition_docx(filename=str(src)))
    if ext == ".pptx":
        return _elements_to_blocks(meta, partition_pptx(filename=str(src)))

    # PDFs: route per-page
    if ext != ".pdf":
        # Fallback: try Unstructured PDF with OCR
        return _elements_to_blocks(meta, partition_pdf(filename=str(src), ocr_language="eng", ocr=True))

    blocks: List[Dict] = []
    has_any_text, page_has_text = pdf_has_text_layer(src)
    page_has_text = page_has_text or []

    # If most pages have text, parse via Unstructured once (faster); otherwise route per OCR
    try:
        if has_any_text:
            els = partition_pdf(filename=str(src), ocr_language="eng", ocr=False,
                                strategy="hi_res", infer_table_structure=False,
                                extract_images_in_pdf=False, pdf_infer_table_structure=False)
            blocks.extend(_elements_to_blocks(meta, els))
    except Exception as e:
        print(f"[extract_pdf] WARN Unstructured non-OCR path failed: {e}")

    # For pages lacking text layer → OCR routing
    if not HAVE_PDF2IMG:
        # Fallback: ask Unstructured to OCR whole file (less optimal but works)
        try:
            els = partition_pdf(filename=str(src), ocr_language="eng", ocr=True)
            blocks.extend(_elements_to_blocks(meta, els))
            return blocks
        except Exception as e:
            print(f"[extract_pdf] ERROR: {e}")
            return blocks

    audit = {"doc_id": meta.doc_id, "pages": []}
    try:
        with pdfplumber.open(str(src)) as pdf:
            total_pages = len(pdf.pages)
    except Exception:
        total_pages = len(page_has_text)

    for i in range(total_pages):
        if i < len(page_has_text) and page_has_text[i]:
            # already parsed by Unstructured non-OCR path above
            continue

        # Rasterize and preprocess
        img_bgr = rasterize_pdf_page(src, i, dpi=RASTER_DPI)
        if img_bgr is None:
            continue
        img_bin, pp_info = preprocess_for_ocr(img_bgr)

        engine_used = None
        avg_conf = 0.0
        blocks_page = []

        # 1) PaddleOCR first
        if HAVE_PADDLE:
            text_paddle, avg_conf, boxes = paddle_ocr_text_and_conf(img_bgr)
            if text_paddle and avg_conf >= LOW_CONF_LINE:
                engine_used = "paddle"
                blocks_page.append({
                    "doc_id": meta.doc_id, "page": i+1, "type": "Text",
                    "text": text_paddle, "layout":{"type":"ocr"},
                    "bbox": None, "conf": avg_conf
                })
            else:
                # 2) Retry: Tesseract on the page (simplified vs per-line)
                if HAVE_TESSERACT:
                    txt_tess = tesseract_ocr_text(img_bin)
                    # crude plausibility: more letters/spaces than symbols
                    plausible = len(re.findall(r"[A-Za-z]", txt_tess)) > len(re.findall(r"[^A-Za-z0-9\s.,;:()$%-]", txt_tess))
                    if plausible and (avg_conf < LOW_CONF_AFTER_RETRY or not text_paddle):
                        engine_used = "tesseract"
                        blocks_page.append({
                            "doc_id": meta.doc_id, "page": i+1, "type": "Text",
                            "text": txt_tess, "layout":{"type":"ocr"}, "bbox": None, "conf": 0.65
                        })

        # 3) Optional cloud fallback
        if engine_used is None and ALLOW_CLOUD_OCR:
            txt = redact_for_cloud("")  # real impl would pass page image
            txt_cloud, conf_cloud, boxes_cloud, engine_used = cloud_ocr_stub(img_bin)
            blocks_page.append({
                "doc_id": meta.doc_id, "page": i+1, "type": "Text",
                "text": txt_cloud, "layout":{"type":"ocr"}, "bbox": None, "conf": conf_cloud
            })

        # If still nothing, mark human review in audit
        needs_review = engine_used is None
        audit["pages"].append({
            "page_no": i+1, "engine": engine_used or "none",
            "avg_conf": round(avg_conf, 3), "preprocess": pp_info,
            "needs_human_review": needs_review
        })

        blocks.extend(blocks_page)

    # Save audit per doc
    with open(AUDIT_DIR / f"{meta.doc_id}.json", "w", encoding="utf-8") as f:
        json.dump(audit, f, ensure_ascii=False, indent=2)

    return blocks

# -------------------------
# Tables (Camelot)
# -------------------------
def extract_tables(meta: DocMeta) -> Tuple[List[Dict], List[Dict]]:
    """
    Extract tables from PDFs with Camelot.
    Saves per-table CSVs under: processed/tables/{doc_id}/table_{i}.csv
    Returns (tables_meta, rows_preview).
    """
    src = Path(meta.raw_path)
    if src.suffix.lower() != ".pdf":
        return [], []

    out_dir = TABLE_DIR / meta.doc_id
    out_dir.mkdir(parents=True, exist_ok=True)

    tables_meta, rows_preview = [], []

    try:
        # Lattice first (NO edge_tol here)
        tables = camelot.read_pdf(
            str(src),
            pages="all",
            flavor="lattice",
            strip_text="\n",
        )
        if tables.n == 0:
            # Fallback to stream (edge_tol allowed here)
            tables = camelot.read_pdf(
                str(src),
                pages="all",
                flavor="stream",
                strip_text="\n",
                edge_tol=50,
            )

        for i, t in enumerate(tables):
            csv_path = out_dir / f"table_{i:03d}.csv"
            t.to_csv(str(csv_path))

            meta_row = {
                "doc_id": meta.doc_id,
                "table_id": f"table_{i:03d}",
                "page": getattr(t, "page", None),
                "rows": t.shape[0] if hasattr(t, "shape") else None,
                "cols": t.shape[1] if hasattr(t, "shape") else None,
                "csv": str(csv_path),
            }
            tables_meta.append(meta_row)

            # tiny preview (best-effort)
            try:
                import pandas as pd
                df = pd.read_csv(csv_path)
                rows_preview.append({
                    "table_id": meta_row["table_id"],
                    "preview": df.head(3).to_dict(orient="records"),
                })
            except Exception:
                pass

    except Exception as e:
        print(f"[extract_tables] WARN on {meta.doc_id}: {e}", file=sys.stderr)

    return tables_meta, rows_preview

# -------------------------
# Normalize & merge (page JSON)
# -------------------------
def normalize_merge(meta: DocMeta, blocks: List[Dict]) -> List[Dict]:
    merged = []
    for blk in blocks:
        text = (blk.get("text") or "").strip()
        if not text: continue
        out = {
            "doc_id": meta.doc_id,
            "chunk_id": f"{meta.doc_id}-p{blk.get('page','')}-{blk.get('type','txt')}",
            "page": blk.get("page", None),
            "doc_type": meta.doc_type,
            "domain": meta.domain,
            "year": meta.year,
            "text": text,
            "layout": {"type": blk.get("type","")},
            "tokens_est": approx_token_count(text),
        }
        merged.append(out)
    return merged

# -------------------------
# Quality Gates
# -------------------------
class SimpleMinhashDeduper:
    def __init__(self): self.seen = set()
    def is_dup(self, text: str) -> bool:
        k = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
        if k in self.seen: return True
        self.seen.add(k); return False

def get_fasttext_label(text: str) -> Optional[Tuple[str, float]]:
    ft = get_fasttext_model()
    if ft is None:
        return None
    try:
        pred = ft.predict(text.replace("\n", " ")[:1000])  # (labels, probs)
        return pred[0][0], float(pred[1][0])
    except Exception:
        return None

def lang_is_english(text: str) -> bool:
    ft = get_fasttext_label(text)
    if ft is not None:
        label, prob = ft
        return (label.endswith("__en") and prob >= 0.7)
    if HAVE_LANGID:
        lang, conf = langid.classify(text[:2000])
        return (lang == "en") and (conf >= 0.7)
    return bool(re.search(r"[A-Za-z]", text))

def mask_pii(text: str) -> str:
    analyzer, anonymizer = get_presidio()
    if analyzer and anonymizer:
        try:
            results = analyzer.analyze(text=text, entities=PII_ENTITIES, language="en")
            if results:
                ops = [{"type": "replace", "entity_type": r.entity_type, "new_value": f"<{r.entity_type}>"} for r in results]
                return anonymizer.anonymize(text=text, analyzer_results=results, operators=ops).text
            return text
        except Exception:
            pass
    # Minimal fallback regex masks
    text = re.sub(r"\b\d{7,}\b", "<NUM>", text)
    text = re.sub(r"\b(\+?1?[\s-]?\(?\d{3}\)?[\s-]?\d{3}[\s-]?\d{4})\b", "<PHONE>", text)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<EMAIL>", text)
    return text

def compute_perplexity(text: str) -> Optional[float]:
    tok, model = get_ppl_model()
    if tok is None or model is None:
        return None
    try:
        enc = tok(text, return_tensors="pt", truncation=True, max_length=PPL_MAX_TOKENS)
        with torch.no_grad():
            out = model(**enc, labels=enc["input_ids"])
            loss = out.loss.item()
        import math
        return math.exp(loss)
    except Exception:
        return None

def quality_filter_blocks(blocks: List[Dict]) -> Tuple[List[Dict], Dict]:
    d = None if DISABLE_DEDUP else SimpleMinhashDeduper()
    kept = []
    stats = {
        "total": len(blocks),
        "dedup": 0,
        "lang_drop": 0,
        "ppl_drop": 0,
        "avg_ppl_kept": None,
        "avg_ppl_dropped": None,
    }
    kept_ppls: List[float] = []
    drop_ppls: List[Optional[float]] = []

    for b in blocks:
        t = b["text"]

        # Dedup (optional)
        if d is not None and d.is_dup(t):
            stats["dedup"] += 1
            continue

        # Language
        if not lang_is_english(t):
            stats["lang_drop"] += 1
            continue

        # PII mask (in-place)
        t2 = mask_pii(t)
        b["text"] = t2

        # Perplexity (optional). If disabled or unavailable → KEEP (no heuristic fallback).
        if not DISABLE_PPL:
            ppl = compute_perplexity(t2)
            if ppl is not None:
                if ppl > PPL_THRESHOLD:
                    stats["ppl_drop"] += 1
                    drop_ppls.append(ppl)
                    continue
                kept_ppls.append(ppl)
            else:
                # transformers unavailable or load failed → keep
                pass

        kept.append(b)

    if kept_ppls:
        stats["avg_ppl_kept"] = round(mean(kept_ppls), 2)
    if drop_ppls:
        dp = [x for x in drop_ppls if x is not None]
        if dp:
            stats["avg_ppl_dropped"] = round(mean(dp), 2)

    return kept, stats

# -------------------------
# Chunking — layout-aware (section-ish)
# -------------------------
def chunk_blocks(blocks: List[Dict], target_tokens: int = 1000) -> List[Dict]:
    chunks = []
    buf, buf_tokens = [], 0
    for b in blocks:
        tok = approx_token_count(b["text"])
        # split at heading-like boundaries (simple heuristic)
        ttype = (b["layout"]["type"] or "").lower()
        is_heading = ttype.startswith(("title","heading","section","listitem"))
        if (buf and (buf_tokens + tok > target_tokens or is_heading)):
            chunks.append({
                "doc_id": buf[0]["doc_id"],
                "doc_type": buf[0]["doc_type"],
                "domain": buf[0]["domain"],
                "year": buf[0]["year"],
                "text": "\n\n".join(x["text"] for x in buf),
                "tokens_est": buf_tokens,
            })
            buf, buf_tokens = [], 0
        buf.append(b); buf_tokens += tok
    if buf:
        chunks.append({
            "doc_id": buf[0]["doc_id"],
            "doc_type": buf[0]["doc_type"],
            "domain": buf[0]["domain"],
            "year": buf[0]["year"],
            "text": "\n\n".join(x["text"] for x in buf),
            "tokens_est": buf_tokens,
        })
    return chunks

# -------------------------
# Exports
# -------------------------
def export_dapt(all_chunks: List[Dict], out_path: Path):
    write_jsonl(out_path, ({"id": f"{c['doc_id']}:{i}", "text": c["text"], "source": c["doc_type"], "year": c["year"]}
                           for i, c in enumerate(all_chunks)))

def export_sft(all_chunks: List[Dict], out_path: Path):
    # Stub: summary-style instruction; replace with real templates per doc_type
    recs = []
    for i, c in enumerate(all_chunks):
        recs.append({
            "instruction": f"Summarize the following {c['doc_type']} content in 3 bullet points.",
            "response": "• [TODO bullet 1]\n• [TODO bullet 2]\n• [TODO bullet 3]",
            "context": c["text"][:2000],
            "source": c["doc_type"], "jurisdiction": "TT"
        })
    write_jsonl(out_path, recs)

def export_eval(heldout_doc_ids: List[str], chunks_by_doc: Dict[str, List[Dict]], out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    for doc_id in heldout_doc_ids:
        path = out_dir / f"eval_{doc_id}.jsonl"
        text = "\n".join(c["text"] for c in chunks_by_doc.get(doc_id, [])[:1])
        write_jsonl(path, [{"question": f"What is a key point from {doc_id}?", "answer": "[GOLD ANSWER HERE]", "context": text}])

# -------------------------
# Metrics
# -------------------------
def _scan_ocr_confidence(audit_dir: Path) -> Optional[float]:
    files = glob.glob(str(audit_dir) + "/*.json")
    confs = []
    for fp in files:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                j = json.load(f)
            for p in j.get("pages", []):
                c = p.get("avg_conf")
                if isinstance(c, (int, float)) and c > 0:
                    confs.append(float(c))
        except Exception:
            pass
    if confs:
        return round(mean(confs), 4)
    return None

def update_quality_metrics(stats_list: List[Dict]):
    total = sum(s.get("total",0) for s in stats_list) or 1
    dedup = sum(s.get("dedup",0) for s in stats_list) / total
    lang_drop = sum(s.get("lang_drop",0) for s in stats_list) / total
    ppl_drop = sum(s.get("ppl_drop",0) for s in stats_list) / total

    kept_ppls = [s.get("avg_ppl_kept") for s in stats_list if s.get("avg_ppl_kept") is not None]
    dropped_ppls = [s.get("avg_ppl_dropped") for s in stats_list if s.get("avg_ppl_dropped") is not None]
    avg_ppl_kept = round(mean(kept_ppls), 2) if kept_ppls else None
    avg_ppl_dropped = round(mean(dropped_ppls), 2) if dropped_ppls else None

    # Proxy CER from audit: cer_est = 1 - avg_conf
    avg_conf = _scan_ocr_confidence(AUDIT_DIR)
    cer_est = round(1.0 - avg_conf, 4) if avg_conf is not None else None

    filters = []
    if not DISABLE_DEDUP:
        filters.append("dedup")
    filters.append("langid_fasttext_fallback_langid" if HAVE_FASTTEXT else "langid_langid_or_heuristic")
    filters.append("presidio_anonymizer" if HAVE_PRESIDIO else "regex_pii_mask")
    if not DISABLE_PPL:
        filters.append("transformers_ppl" if HAVE_TRANSFORMERS else "ppl_skipped_no_transformers")
    else:
        filters.append("ppl_skipped_disabled")

    payload = {
        "summary": {
            "total_blocks": total,
            "dedup_rate": round(dedup, 4),
            "lang_drop_rate": round(lang_drop, 4),
            "drop_ppl_percent": round(ppl_drop, 4),
            "avg_ppl_kept": avg_ppl_kept,
            "avg_ppl_dropped": avg_ppl_dropped,
            "avg_cer_ocr_proxy": cer_est,           # ~ 1 - avg_conf
            "avg_ocr_confidence": avg_conf,         # for transparency
        },
        "filters_applied": filters,
        "updated_at": int(time.time())
    }
    QUALITY_JSON.parent.mkdir(parents=True, exist_ok=True)
    with open(QUALITY_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

# -------------------------
# Main
# -------------------------
def process_pipeline(ingest_csv: Path, target_tokens: int = 1000, heldout_ratio: float = 0.1):
    ensure_dirs()

    print(f"[PIPELINE] Flags: DISABLE_DEDUP={DISABLE_DEDUP} DISABLE_PPL={DISABLE_PPL} "
          f"ALLOW_CLOUD_OCR={ALLOW_CLOUD_OCR} PPL_MODEL_NAME='{PPL_MODEL_NAME}'")

    print(f"[PIPELINE] Stage 1: Ingest & Download from {ingest_csv}")
    metas = stage_one_download(ingest_csv)
    metas = [m for m in metas if m.status == "downloaded"]
    if not metas:
        print("No documents downloaded successfully. Exiting.")
        return

    all_chunks: List[Dict] = []
    chunks_by_doc: Dict[str, List[Dict]] = {}
    stats_list: List[Dict] = []

    RAW_BLOCKS_DIR = EXTRACT_DIR / "text"
    RAW_BLOCKS_DIR.mkdir(parents=True, exist_ok=True)

    print("[PIPELINE] Stage 2–5: Extract (digital+OCR) → Tables → Normalize → Quality → Chunk")
    for meta in tqdm(metas, desc="Extract+Normalize"):
        # Text extraction w/ OCR routing where needed
        text_blocks = extract_text_blocks(meta)
        with open(RAW_BLOCKS_DIR / f"{meta.doc_id}.json", "w", encoding="utf-8") as f:
            json.dump(text_blocks, f, ensure_ascii=False, indent=2)

        # Tables (side-effect: CSVs under processed/tables/)
        extract_tables(meta)

        # Normalize
        merged = normalize_merge(meta, text_blocks)

        # Quality filters / gates
        filtered, stats = quality_filter_blocks(merged)
        stats_list.append(stats)

        # Chunk
        chunks = chunk_blocks(filtered, target_tokens=target_tokens)
        all_chunks.extend(chunks)
        chunks_by_doc.setdefault(meta.doc_id, []).extend(chunks)

    update_quality_metrics(stats_list)

    # Held-out selection for eval
    heldout_n = max(1, int(len(metas) * heldout_ratio))
    heldout_ids = [m.doc_id for m in metas[:heldout_n]]

    print("[PIPELINE] Stage 6: Exports (DAPT, SFT, Eval)")
    export_dapt(all_chunks, EXPORT_DIR / "train_dapt.jsonl")
    export_sft(all_chunks, EXPORT_DIR / "train_sft.jsonl")
    export_eval(heldout_ids, chunks_by_doc, EXPORT_DIR)

    print(f"Done. DAPT: {EXPORT_DIR/'train_dapt.jsonl'} | SFT: {EXPORT_DIR/'train_sft.jsonl'} | Eval: {EXPORT_DIR}")

def parse_args():
    ap = argparse.ArgumentParser(description="TT Gov Data Pipeline (local-first OCR routing)")
    ap.add_argument("--ingest", type=str, required=True, help="Path to ingest.csv")
    ap.add_argument("--target_tokens", type=int, default=1000, help="Chunk target token size")
    ap.add_argument("--heldout_ratio", type=float, default=0.1, help="Held-out docs ratio for eval_*")
    return ap.parse_args()

if __name__ == "__main__":
    args = parse_args()
    process_pipeline(Path(args.ingest), target_tokens=args.target_tokens, heldout_ratio=args.heldout_ratio)
