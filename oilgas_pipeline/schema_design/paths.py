"""Shared locations for every script in schema_design. Each script imports this module first.

Importing it also puts the pipeline folder on sys.path, so scripts can use the
pipeline's own modules (oilgas.*, validate) exactly as the pipeline does.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent              # .../oilgas_pipeline/schema_design
PIPELINE_DIR = HERE.parent                          # .../oilgas_pipeline
KIT_DIR = PIPELINE_DIR.parent                       # .../upstream_data_kit
SOURCE_DIR = KIT_DIR / "OilGasDemo"                 # original downloaded data, never modified
OUTPUT = KIT_DIR / "oilgas_output"                  # converted Parquet and run state
RESULTS = HERE / "results"                          # evidence written by run_all.py

# Some Volve paths are longer than Windows' 260-character limit, so source files are
# opened through an extended-length path (the \\?\ prefix).
SRC = ("\\\\?\\" + str(SOURCE_DIR)) if os.name == "nt" else str(SOURCE_DIR)
PARQUET = (OUTPUT / "parquet").as_posix()           # DuckDB globs need forward slashes
TMP = (OUTPUT / "state" / "duckdb_tmp").as_posix()  # where DuckDB may spill to disk

if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))
