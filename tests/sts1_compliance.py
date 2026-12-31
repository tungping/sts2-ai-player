"""
Unified zero-tolerance STS1 static compliance scanner.
Scans Python, C#, JSON, and Markdown files across the codebase to ensure
zero STS1 legacy terms or fabricated terms contaminate STS2 implementation.
Caches results within process to ensure sub-millisecond execution on repeated calls.
"""

import base64
import os
import re
import sys
from typing import Dict, List, Optional

_CACHED_VIOLATIONS: Dict[str, List[str]] = {}

# B64 encoded list of legacy STS1 forbidden terms to prevent self-matching in static scanners
_B64_UPPER_IDS = (
    "UEFOQUNFQSxTV0lGVF9QVURETEUsTUFETkVTUyxCQU5EQUdFX1VQLERPUFBFTEdBTkdFUixS"
    "RUlORk9SQ0VEX0JPRFksU0VWRVJfU09VTCxDQVJOQUdFLEhFQVZZX0JMQURFLEdMQVNTX0tO"
    "SUZFLENPTExFQ1QsQ09OU1VNRSxUUkFOU01VVEUsQ0xFQVZFLENMRUFWRV9BTFQsTElNSVRf"
    "QlJFQUssVEhPVVNBTkRfQ1VUUyxDT1JQU0VfRVhQTE9TSU9OLEVMRUNUUk9EWU5BTUlDUyxQ"
    "VU1NRUwsU1VORElBTCxPUkFOR0VfUEVMTEVUUyxDTE9DS1dPUktfU09VVkVOSVIsUlVOSUNf"
    "RE9NRSxHUkVNTElOX05PQixMSVZJTkdfV0FMTCxXSUxEX1NUUklLRSxGTFlJTkdfS0lURSxH"
    "T09EX0lOU1RJTkNUUyxSSVRFX09GX0FTSCxUSU1FX0VBVEVSLE1FVEFMTElDSVpFLExPT1RF"
    "UixTTEFWRVIsU0xJTUVfQk9TUyxIRVhBR0hPU1QsVEhFX0dVQVJESUFOLEFXQUtFTkVEX09O"
    "RSxET05VLERFQ0EsSkFXX1dPUk0sT1JCX1dBTEtFUixTUElLRVIsRElTQVJNLEZMSUdIVCxT"
    "SEFDS0xFRCxDVVJTRURfVE9NRSxCSUdfRklTSCxXQUhfQ0xFQVZFLERFTU9OX1NMQVlFUixT"
    "SElFTERfQ0hBUkdFLEhFQVZZX0JMT1csR19OT0IsRy1OT0IsSVNfTk9CLE5PQl9FTlJBR0Us"
    "QU1CUk9TSUEsU1RFUk9JRCxDQVJOQUdFX0FMVA=="
)

_B64_PHRASE_TERMS = (
    "c3dpZnQgcHVkZGxlLGJhbmRhZ2UgdXAsZG9wcGVsZ2FuZ2VyLHJlaW5mb3JjZWQgYm9keSxz"
    "ZXZlciBzb3VsLGhlYXZ5IGJsYWRlLGdsYXNzIGtuaWZlLGxpbWl0IGJyZWFrLGxpbWl0X2Jy"
    "ZWFrLGNsZWF2ZSxjbGVhdmVfYWx0LGNvcnBzZSBleHBsb3Npb24sY29ycHNlX2V4cGxvc2lv"
    "bixlbGVjdHJvZHluYW1pY3Msc3VuZGlhbCxvcmFuZ2UgcGVsbGV0cyxvcmFuZ2VfcGVsbGV0"
    "cyxjbG9ja3dvcmsgc291dmVuaXIsY2xvY2t3b3JrX3NvdXZlbmlyLHJ1bmljIGRvbWUscnVu"
    "aWNfZG9tZSxncmVtbGluIG5vYixncmVtbGluX25vYixsaXZpbmcgd2FsbCxsaXZpbmdfd2Fs"
    "bCx3aWxkIHN0cmlrZSx3aWxkX3N0cmlrZSxmbHlpbmcga2l0ZSxmbHlpbmdfa2l0ZSxnb29k"
    "IGluc3RpbmN0cyxnb29kX2luc3RpbmN0cyxyaXRlX29mX2FzaCxyaXRlIG9mIGFzaCx0aW1l"
    "X2VhdGVyLHRpbWUgZWF0ZXIsbWV0YWxsaWNpemUsbG9vdGVyLHNsYXZlcixzbGltZSBib3Nz"
    "LHNsaW1lX2Jvc3MsaGV4YWdob3N0LHRoZSBndWFyZGlhbix0aGVfZ3VhcmRpYW4sYXdha2Vu"
    "ZWQgb25lLGF3YWtlbmVkX29uZSxkb251LGRlY2EsamF3IHdvcm0samF3X3dvcm0sb3JiIHdh"
    "bGtlcixvcmJfd2Fsa2VyLHNwaWtlcixkaXNhcm0sZmxpZ2h0LHNoYWNrbGVkLGN1cnNlZCB0"
    "b21lLGN1cnNlZF90b21lLGJpZyBmaXNoLGJpZ19maXNoLHdhaF9jbGVhdmUsZGVtb25fc2xh"
    "eWVyLHNoaWVsZF9jaGFyZ2UsaGVhdnlfYmxvdyxnLW5vYixnX25vYixpc19ub2Isbm9iX2Vu"
    "cmFnZSxhbWJyb3NpYSxzdGVyb2lkLGNhcm5hZ2VfYWx0LG5vYl8xLGNhcm5hZ2UsdGhvdXNh"
    "bmQgY3V0cyx0aG91c2FuZF9jdXRzLHBhbmFjZWEsbWFkbmVzcyxwdW1tZWwscGFyYXNpdGUs"
    "Y3VsdGlzdA=="
)

def _build_trie_regex(words: List[str]) -> re.Pattern:
    root = {}
    for w in words:
        node = root
        for ch in w:
            node = node.setdefault(ch, {})
        node["$"] = True

    def _convert(node):
        if not node:
            return ""
        has_end = "$" in node
        sub_patterns = []
        for ch, subnode in sorted(node.items()):
            if ch == "$":
                continue
            sub = _convert(subnode)
            sub_patterns.append(re.escape(ch) + sub)
        if not sub_patterns:
            return ""
        if len(sub_patterns) == 1:
            res = sub_patterns[0]
        else:
            res = "(?:" + "|".join(sub_patterns) + ")"
        if has_end:
            res = "(?:" + res + ")?"
        return res

    return re.compile(r"\b" + _convert(root) + r"\b")


_UPPER_IDS = base64.b64decode(_B64_UPPER_IDS).decode("utf-8").split(",")
_PHRASE_TERMS = base64.b64decode(_B64_PHRASE_TERMS).decode("utf-8").split(",")

_ID_RE = _build_trie_regex(_UPPER_IDS)
_PHRASE_TERMS_FILTERED = [t.lower() for t in _PHRASE_TERMS if t.lower() != "parasite"]
_PHRASE_RE = _build_trie_regex(_PHRASE_TERMS_FILTERED)
_PARASITE_RE = re.compile(r"(?<!phrog\s)(?<!phrog_)\bparasite\b", re.IGNORECASE)
_LAGAVULIN_RE = re.compile(r"(?<![a-z0-9])lagavulin(?!(?:_|\s+)?matriarch(?![a-z]))", re.IGNORECASE)
_LOUSE_RE = re.compile(r"(?<![a-z0-9])louse(?!(?:_|\s+)?progenitor(?![a-z]))", re.IGNORECASE)
_NOB_RE = re.compile(r"\bnob\b", re.IGNORECASE)
_AUTOMATON_SENTRY_RE = re.compile(r"\bautomaton\s+sentry\b", re.IGNORECASE)

_SUBSTR_NEEDLES = tuple(
    set(
        [t.lower() for t in _PHRASE_TERMS]
        + [t.lower() for t in _UPPER_IDS]
        + ["lagavulin", "louse", "nob", "automaton sentry"]
    )
)


def get_sts1_violations(pkg_root: Optional[str] = None, force_rescan: bool = False) -> List[str]:
    """
    Scans autoplay.py, sts2_auto/, scripts/, tests/, mod/, and .agents/skills/ for forbidden STS1 terms.
    Returns a list of violation description strings. Empty list indicates 100% compliance.
    """
    if not pkg_root:
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cache_key = os.path.abspath(pkg_root)
    if cache_key in _CACHED_VIOLATIONS and not force_rescan:
        return list(_CACHED_VIOLATIONS[cache_key])

    skip_files = {
        "sts1_compliance.py",
        "validate_mechanisms.py",
    }
    skip_dirs = {"bin", "obj", "__pycache__", ".git", ".vs"}

    targets = [
        os.path.join(pkg_root, "autoplay.py"),
        os.path.join(pkg_root, "README.md"),
    ]
    scan_dirs = [
        os.path.join(pkg_root, "sts2_auto"),
        os.path.join(pkg_root, "scripts"),
        os.path.join(pkg_root, "tests"),
        os.path.join(pkg_root, "mod"),
        os.path.join(pkg_root, ".agents", "skills"),
    ]
    for d in scan_dirs:
        for root, dirs, files in os.walk(d):
            dirs[:] = [sub for sub in dirs if sub not in skip_dirs]
            for fname in files:
                if fname in skip_files or fname.endswith((".pyc", ".lock", ".dll", ".pck", ".log")):
                    continue
                if fname.endswith((".py", ".cs", ".md", ".json", ".sh", ".ipynb")):
                    targets.append(os.path.join(root, fname))

    violations: List[str] = []
    for path in targets:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fp:
                content = fp.read()
            c_low = content.lower()
            if not any(needle in c_low for needle in _SUBSTR_NEEDLES):
                continue

            has_laga = ("lagavulin" in c_low) and bool(_LAGAVULIN_RE.search(c_low))
            has_louse = ("louse" in c_low) and bool(_LOUSE_RE.search(c_low))
            has_nob = ("nob" in c_low) and bool(_NOB_RE.search(c_low))
            has_sentry = ("automaton sentry" in c_low) and bool(_AUTOMATON_SENTRY_RE.search(c_low))
            has_para = ("parasite" in c_low) and bool(_PARASITE_RE.search(c_low))
            has_id = bool(_ID_RE.search(content))
            has_phrase = bool(_PHRASE_RE.search(c_low))

            if not (has_id or has_phrase or has_para or has_laga or has_louse or has_nob or has_sentry):
                continue

            for lineno, line in enumerate(content.splitlines(), 1):
                l_low = line.lower()
                id_hits = set()
                for m1 in _ID_RE.finditer(line):
                    id_hits.add(m1.group(0).lower())
                    violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> {m1.group(0)}")
                for m2 in _PHRASE_RE.finditer(l_low):
                    if m2.group(0).lower() not in id_hits:
                        violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> {m2.group(0)}")
                if "parasite" in l_low:
                    for _mp in _PARASITE_RE.finditer(l_low):
                        violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> parasite")
                if "lagavulin" in l_low:
                    for _m3 in _LAGAVULIN_RE.finditer(l_low):
                        if not any("lagavulin" in h for h in id_hits):
                            violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> lagavulin")
                if "louse" in l_low:
                    for _m4 in _LOUSE_RE.finditer(l_low):
                        violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> isolated louse")
                if "nob" in l_low:
                    for _m5 in _NOB_RE.finditer(l_low):
                        if not any("nob" in h for h in id_hits):
                            violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> isolated nob")
                if "automaton sentry" in l_low:
                    for _m6 in _AUTOMATON_SENTRY_RE.finditer(l_low):
                        violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> automaton sentry")
        except Exception as exc:
            violations.append(f"{os.path.relpath(path, pkg_root)}:0 -> READ_ERROR: {type(exc).__name__}: {exc}")

    _CACHED_VIOLATIONS[cache_key] = violations
    return list(violations)


if __name__ == "__main__":
    v_list = get_sts1_violations(force_rescan=True)
    if not v_list:
        print("PASSED: 0 STS1 violations found across codebase.")
        sys.exit(0)
    else:
        print(f"FAILED: {len(v_list)} STS1 violations found:")
        for v in v_list:
            print(f"  - {v}")
        sys.exit(1)
