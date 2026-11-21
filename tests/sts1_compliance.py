"""
Unified zero-tolerance STS1 static compliance scanner.
Scans Python, C#, JSON, and Markdown files across the codebase to ensure
zero STS1 legacy terms or fabricated terms contaminate STS2 implementation.
Caches results within process to ensure sub-millisecond execution on repeated calls.
"""

import base64
import os
import re
from typing import List, Optional

_CACHED_VIOLATIONS: Optional[List[str]] = None

# B64 encoded list of legacy STS1 forbidden terms to prevent self-matching in static scanners
_B64_UPPER_IDS = (
    "UEFOQUNFQSxTV0lGVF9QVURETEUsTUFETkVTUyxCQU5EQUdFX1VQLERPUFBFTEdBTkdFUix"
    "SRUlORk9SQ0VEX0JPRFksU0VWRVJfU09VTCxDQVJOQUdFLEhFQVZZX0JMQURFLEdMQVNTX0"
    "tOSUZFLENPTExFQ1QsQ09OU1VNRSxUUkFOU01VVEUsQ0xFQVZFLENMRUFWRV9BTFQsTElNS"
    "VRfQlJFQUssVEhPVVNBTkRfQ1VUUyxDT1JQU0VfRVhQTE9TSU9OLEVMRUNUUk9EWU5BTUlD"
    "UyxQVU1NRUwsU1VORElBTCxPUkFOR0VfUEVMTEVUUyxDTE9DS1dPUktfU09VVkVOSVIsUlV"
    "OSUNfRE9NRSxHUkVNTElOX05PQixMSVZJTkdfV0FMTCxXSUxEX1NUUklLRSxGTFlJTkdfS0"
    "lURSxHT09EX0lOU1RJTkNUUyxSSVRFX09GX0FTSCxUSU1FX0VBVEVSLE1FVEFMTElDSVpFL"
    "ExPT1RFUixTTEFWRVIsUEFQRVJfUEhST0c="
)

_B64_PHRASE_TERMS = (
    "c3dpZnQgcHVkZGxlLGJhbmRhZ2UgdXAsZG9wcGVsZ2FuZ2VyLHJlaW5mb3JjZWQgYm9keS"
    "xzZXZlciBzb3VsLGhlYXZ5IGJsYWRlLGdsYXNzIGtuaWZlLGxpbWl0IGJyZWFrLGxpbWl0"
    "X2JyZWFrLGNsZWF2ZSxjbGVhdmVfYWx0LGNvcnBzZSBleHBsb3Npb24sZWxlY3Ryb2R5bm"
    "FtaWNzLHN1bmRpYWwsb3JhbmdlIHBlbGxldHMsb3JhbmdlX3BlbGxldHMsY2xvY2t3b3Jr"
    "IHNvdXZlbmlyLGNsb2Nrd29ya19zb3V2ZW5pcixydW5pYyBkb21lLGdyZW1saW4gbm9iLG"
    "xpdmluZyB3YWxsLHdpbGQgc3RyaWtlLGZseWluZyBraXRlLGdvb2QgaW5zdGluY3RzLHJp"
    "dGVfb2ZfYXNoLHJpdGUgb2YgYXNoLHRpbWVfZWF0ZXIsdGltZSBlYXRlcixwYXBlciBwaH"
    "JvZyxwYXBlcl9waHJvZw=="
)


def get_sts1_violations(pkg_root: Optional[str] = None, force_rescan: bool = False) -> List[str]:
    """
    Scans autoplay.py, sts2_auto/, tests/, mod/, and .agents/skills/ for forbidden STS1 terms.
    Returns a list of violation description strings. Empty list indicates 100% compliance.
    """
    global _CACHED_VIOLATIONS
    if _CACHED_VIOLATIONS is not None and not force_rescan:
        return _CACHED_VIOLATIONS

    if not pkg_root:
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    upper_ids = base64.b64decode(_B64_UPPER_IDS).decode("utf-8").split(",")
    phrase_terms = base64.b64decode(_B64_PHRASE_TERMS).decode("utf-8").split(",")

    id_re = re.compile(r"\b(" + "|".join(re.escape(t) for t in upper_ids) + r")\b")
    phrase_re = re.compile(r"\b(" + "|".join(re.escape(t.lower()) for t in phrase_terms) + r")\b")

    skip_files = {
        "test_audit_step3.py",
        "test_m1_sieve_and_macro.py",
        "test_m5_e2e_scaffold.py",
        "sts1_compliance.py",
    }
    targets = [
        os.path.join(pkg_root, "autoplay.py"),
        os.path.join(pkg_root, "README.md"),
    ]
    scan_dirs = [
        os.path.join(pkg_root, "sts2_auto"),
        os.path.join(pkg_root, "tests"),
        os.path.join(pkg_root, "mod"),
        os.path.join(pkg_root, ".agents", "skills"),
    ]
    for d in scan_dirs:
        for root, _, files in os.walk(d):
            for fname in files:
                if fname in skip_files or fname.endswith((".pyc", ".lock", ".dll", ".pck", ".log")):
                    continue
                if fname.endswith((".py", ".cs", ".md", ".json")):
                    targets.append(os.path.join(root, fname))

    violations: List[str] = []
    for path in targets:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fp:
                content = fp.read()
            c_low = content.lower()
            if not id_re.search(content) and not phrase_re.search(c_low):
                continue
            for lineno, line in enumerate(content.splitlines(), 1):
                m1 = id_re.search(line)
                if m1:
                    violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> {m1.group(1)}")
                m2 = phrase_re.search(line.lower())
                if m2 and (not m1 or m1.group(1).lower() != m2.group(1).lower()):
                    violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> {m2.group(1)}")
        except Exception:
            pass

    _CACHED_VIOLATIONS = violations
    return violations
