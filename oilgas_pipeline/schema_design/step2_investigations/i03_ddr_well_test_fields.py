"""List every field of the rare wellTestInfo section so the DDR_WELL_TEST table covers all of them.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os
from lxml import etree
X = SRC + "\\Volve\\Volve_Well_technical_data\\Well_technical_data\\Daily Drilling Report - XML Version"
NS = "{http://www.witsml.org/schemas/1series}"
seen = {}
for f in os.listdir(X):
    r = etree.parse(os.path.join(X, f)).getroot().find(NS + "drillReport")
    for c in r.findall(NS + "wellTestInfo"):
        for s in c:
            seen[s.tag.replace(NS, "")] = bool(s.get("uom"))
print(seen)
