#!/usr/bin/env python3
"""
Pack a minimal private STS2 headless runtime bundle for Linux/Cloud sampling.

Collects ONLY the runtime assets required by `scripts/headless_sampler.py` and
`Sts2Headless.dll` while preserving `.local/...` relative paths so extracting
into any cloned repository root lands inside git-ignored `.local/`:
  - `.local/catalog_<build_id>.json`
  - `.local/sim_vendor/sts2-cli/lib/*.dll` (excludes `sts2.dll.original`)
  - `.local/sim_vendor/sts2-cli/localization_eng/*.json`
  - `.local/sim_vendor/sts2-cli/localization_zhs/*.json`
  - `.local/sim_vendor/sts2-cli/src/Sts2Headless/bin/Release/net9.0/{Sts2Headless.dll,GodotSharp.dll,Sts2Headless.deps.json,Sts2Headless.runtimeconfig.json}`
    (platform-neutral .NET 9 managed IL only; excludes macOS apphost & PDBs)

NEVER commit the resulting archive to Git — upload it directly as a private
runtime artifact to your cloud sampling session.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from typing import Any, Dict, List, Optional, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SIM_ROOT = os.path.join(PROJECT_DIR, ".local", "sim_vendor", "sts2-cli")

MANAGED_HEADLESS_FILES = (
    "Sts2Headless.dll",
    "GodotSharp.dll",
    "Sts2Headless.deps.json",
    "Sts2Headless.runtimeconfig.json",
)

FORBIDDEN_BASENAMES = frozenset({
    "sts2.dll.original",
    "Sts2Headless",
    "Sts2Headless.exe",
    ".DS_Store",
})


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_runtime_entries(
    *,
    project_dir: str = PROJECT_DIR,
    sim_root: Optional[str] = None,
    build_id: str = "v0.115.0",
    catalog_path: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """Return sorted list of `(abs_src_path, archive_rel_path)` pairs.

    Raises `FileNotFoundError` if any required runtime component is missing.
    """
    sim_dir = os.path.abspath(sim_root or os.path.join(project_dir, ".local", "sim_vendor", "sts2-cli"))
    cat_path = os.path.abspath(catalog_path or os.path.join(project_dir, ".local", f"catalog_{build_id}.json"))
    lib_dir = os.path.join(sim_dir, "lib")
    bin_dir = os.path.join(sim_dir, "src", "Sts2Headless", "bin", "Release", "net9.0")
    loc_eng_dir = os.path.join(sim_dir, "localization_eng")
    loc_zhs_dir = os.path.join(sim_dir, "localization_zhs")

    missing: List[str] = []
    if not os.path.isfile(cat_path):
        missing.append(cat_path)
    if not os.path.isfile(os.path.join(lib_dir, "sts2.dll")):
        missing.append(os.path.join(lib_dir, "sts2.dll"))
    for fname in MANAGED_HEADLESS_FILES:
        fpath = os.path.join(bin_dir, fname)
        if not os.path.isfile(fpath):
            missing.append(fpath)
    if not os.path.isdir(loc_eng_dir):
        missing.append(loc_eng_dir)
    if missing:
        raise FileNotFoundError("Missing required runtime files:\n  - " + "\n  - ".join(missing))

    entries: List[Tuple[str, str]] = [
        (cat_path, f".local/catalog_{build_id}.json"),
    ]

    # Companion DLLs + patched sts2.dll (strictly *.dll only, excluding backups)
    for name in sorted(os.listdir(lib_dir)):
        if name in FORBIDDEN_BASENAMES or not name.lower().endswith(".dll"):
            continue
        full = os.path.join(lib_dir, name)
        if os.path.isfile(full):
            entries.append((full, f".local/sim_vendor/sts2-cli/lib/{name}"))

    # Platform-neutral managed headless host IL
    for name in MANAGED_HEADLESS_FILES:
        full = os.path.join(bin_dir, name)
        entries.append((full, f".local/sim_vendor/sts2-cli/src/Sts2Headless/bin/Release/net9.0/{name}"))

    # Localization JSON tables
    for loc_name, loc_dir in (("localization_eng", loc_eng_dir), ("localization_zhs", loc_zhs_dir)):
        if not os.path.isdir(loc_dir):
            continue
        for name in sorted(os.listdir(loc_dir)):
            if name in FORBIDDEN_BASENAMES or not name.lower().endswith(".json"):
                continue
            full = os.path.join(loc_dir, name)
            if os.path.isfile(full):
                entries.append((full, f".local/sim_vendor/sts2-cli/{loc_name}/{name}"))

    return entries


def build_manifest(entries: List[Tuple[str, str]], build_id: str) -> Dict[str, Any]:
    files_meta: List[Dict[str, Any]] = []
    total_bytes = 0
    sts2_sha = ""
    for src, arc in entries:
        size = os.path.getsize(src)
        digest = sha256_file(src)
        total_bytes += size
        if arc.endswith("/lib/sts2.dll"):
            sts2_sha = digest
        files_meta.append({"path": arc, "bytes": size, "sha256": digest})
    return {
        "schema_ver": "sts2_cloud_runtime_v1",
        "build_id": build_id,
        "created_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "file_count": len(files_meta),
        "total_uncompressed_bytes": total_bytes,
        "sts2_dll_sha256": sts2_sha,
        "files": files_meta,
    }


def pack_runtime_bundle(
    output_path: str,
    *,
    project_dir: str = PROJECT_DIR,
    sim_root: Optional[str] = None,
    build_id: str = "v0.115.0",
    catalog_path: Optional[str] = None,
) -> Dict[str, Any]:
    entries = collect_runtime_entries(
        project_dir=project_dir,
        sim_root=sim_root,
        build_id=build_id,
        catalog_path=catalog_path,
    )
    manifest = build_manifest(entries, build_id=build_id)
    out_abs = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)

    with tarfile.open(out_abs, "w:gz", compresslevel=6) as tf:
        for src, arc in entries:
            ti = tf.gettarinfo(src, arcname=arc)
            ti.uid = 0
            ti.gid = 0
            ti.uname = ""
            ti.gname = ""
            ti.mode = 0o644
            with open(src, "rb") as fp:
                tf.addfile(ti, fp)

        manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        mi = tarfile.TarInfo(name=".local/cloud_runtime_manifest.json")
        mi.size = len(manifest_bytes)
        mi.mtime = int(time.time())
        mi.mode = 0o644
        tf.addfile(mi, io.BytesIO(manifest_bytes))

    manifest["archive_path"] = out_abs
    manifest["archive_bytes"] = os.path.getsize(out_abs)
    manifest["archive_sha256"] = sha256_file(out_abs)
    return manifest


PE_MACHINE_AMD64 = 0x8664
PE_MACHINE_ARM64 = 0xAA64
PE_OPT_MAGIC_PE32PLUS = 0x020B
COMIMAGE_FLAGS_ILONLY = 0x00000001
DEFAULT_HARMONY_NET10_VERSION = "2.4.3"


def _normalize_target_arch(target_arch: Optional[str] = None) -> str:
    raw = (target_arch or platform.machine() or "").strip().lower()
    if raw in ("x86_64", "amd64", "x64"):
        return "x64"
    if raw in ("arm64", "aarch64"):
        return "arm64"
    raise ValueError(f"Unsupported host/target architecture: '{raw}'")


def align_pe_arch_for_host(dll_path: str, target_arch: Optional[str] = None) -> Dict[str, Any]:
    """Align the 2-byte PE COFF Machine header of a pure-IL PE32+ assembly to the host arch.

    Apple Silicon Steam installs ship `sts2.dll` as 100% pure managed IL
    (`COMIMAGE_FLAGS_ILONLY`, no ReadyToRun native code, zero PE checksum) but
    tagged with `IMAGE_FILE_MACHINE_ARM64 (0xAA64)`. CoreCLR on Linux x64 refuses
    to load a `0xAA64`-tagged PE even though the IL is architecture-neutral;
    updating ONLY the 2-byte COFF Machine field to `0x8664` (`AMD64`) makes it
    load cleanly on Linux x64 (and vice versa on ARM64 hosts).
    """
    norm_arch = _normalize_target_arch(target_arch)
    desired_mach = PE_MACHINE_AMD64 if norm_arch == "x64" else PE_MACHINE_ARM64

    with open(dll_path, "rb") as fp:
        data = bytearray(fp.read())
    if len(data) < 0x100 or data[:2] != b"MZ":
        raise ValueError(f"Not a valid PE file: {dll_path}")

    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 + 240 > len(data) or data[pe_off:pe_off + 4] != b"PE\x00\x00":
        raise ValueError(f"Invalid PE signature in {dll_path}")

    mach = struct.unpack_from("<H", data, pe_off + 4)[0]
    num_sec = struct.unpack_from("<H", data, pe_off + 6)[0]
    opt_sz = struct.unpack_from("<H", data, pe_off + 20)[0]
    opt_magic = struct.unpack_from("<H", data, pe_off + 24)[0]
    checksum = struct.unpack_from("<I", data, pe_off + 24 + 64)[0]

    if mach == desired_mach:
        return {"changed": False, "arch": norm_arch, "machine": f"0x{mach:04x}", "path": dll_path}
    if mach not in (PE_MACHINE_AMD64, PE_MACHINE_ARM64):
        return {"changed": False, "arch": norm_arch, "machine": f"0x{mach:04x}", "path": dll_path}
    if opt_magic != PE_OPT_MAGIC_PE32PLUS:
        raise ValueError(f"Refusing to retarget non-PE32+ assembly (opt_magic=0x{opt_magic:x}): {dll_path}")

    clr_rva, clr_sz = struct.unpack_from("<II", data, pe_off + 24 + 224)
    if clr_rva == 0 or clr_sz < 72:
        raise ValueError(f"Refusing to retarget non-CLR assembly: {dll_path}")

    sec_off = pe_off + 24 + opt_sz
    cor_flags = None
    r2r_rva = None
    for i in range(num_sec):
        s = sec_off + i * 40
        vsize, vrva, rsize, rptr = struct.unpack_from("<IIII", data, s + 8)
        if vrva <= clr_rva < vrva + max(vsize, rsize):
            foff = rptr + (clr_rva - vrva)
            cor_flags = struct.unpack_from("<I", data, foff + 16)[0]
            r2r_rva, _ = struct.unpack_from("<II", data, foff + 64)
            break

    if cor_flags is None or not (cor_flags & COMIMAGE_FLAGS_ILONLY):
        raise ValueError(f"Refusing to retarget non-ILONLY assembly (cor_flags={cor_flags}): {dll_path}")
    if r2r_rva:
        raise ValueError(f"Refusing to retarget ReadyToRun native assembly (r2r_rva=0x{r2r_rva:x}): {dll_path}")
    if checksum != 0:
        raise ValueError(f"Refusing to retarget PE with non-zero checksum (0x{checksum:x}): {dll_path}")

    struct.pack_into("<H", data, pe_off + 4, desired_mach)
    tmp_path = dll_path + ".archtmp"
    with open(tmp_path, "wb") as fp:
        fp.write(data)
    os.replace(tmp_path, dll_path)
    return {
        "changed": True,
        "arch": norm_arch,
        "before_machine": f"0x{mach:04x}",
        "after_machine": f"0x{desired_mach:04x}",
        "path": dll_path,
    }


def _read_url_chunked(url: str, *, timeout: float = 60.0, chunk_size: int = 65536) -> bytes:
    """Download `url` in chunks and reject truncated bodies when Content-Length is provided."""
    req = urllib.request.Request(url, headers={"User-Agent": "sts2-cloud-runtime/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        expected_len: Optional[int] = None
        raw_cl = resp.headers.get("Content-Length") if getattr(resp, "headers", None) is not None else None
        if raw_cl:
            try:
                parsed = int(str(raw_cl).strip())
                if parsed >= 0:
                    expected_len = parsed
            except ValueError:
                expected_len = None

        buf = bytearray()
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            buf.extend(chunk)

    if expected_len is not None and len(buf) != expected_len:
        raise http.client.IncompleteRead(bytes(buf), max(0, expected_len - len(buf)))
    return bytes(buf)


def _download_with_curl(url: str, *, timeout: float = 180.0, retries: int = 3) -> bytes:
    """Fallback downloader using system `curl` with built-in retry handling."""
    curl_bin = shutil.which("curl")
    if not curl_bin:
        raise FileNotFoundError("curl executable not found in PATH")
    fd, tmp_path = tempfile.mkstemp(prefix="sts2_harmony_", suffix=".nupkg")
    os.close(fd)
    try:
        cmd = [
            curl_bin,
            "-fsSL",
            "--retry",
            str(max(1, int(retries))),
            "--retry-delay",
            "2",
            "--connect-timeout",
            "20",
            "--max-time",
            str(max(30, int(timeout))),
            "-o",
            tmp_path,
            url,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"curl failed (rc={res.returncode}): {err_msg}")
        with open(tmp_path, "rb") as fp:
            return fp.read()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _extract_harmony_net10_dll(nupkg_bytes: bytes, version: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(nupkg_bytes)) as zf:
        entry = next(
            (n for n in zf.namelist() if n.lower() == "lib/net10.0/0harmony.dll"),
            None,
        )
        if not entry:
            raise RuntimeError(f"lib/net10.0/0Harmony.dll not found in Lib.Harmony {version}")
        dll_bytes = zf.read(entry)
    if not dll_bytes:
        raise RuntimeError(f"Empty lib/net10.0/0Harmony.dll in Lib.Harmony {version}")
    return dll_bytes


def _marker_matches_target(marker_path: str, target_path: str, version: str) -> bool:
    """Return True only when the marker records matching version, byte size, and SHA-256."""
    try:
        with open(marker_path, "r", encoding="utf-8") as fp:
            meta = json.load(fp)
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    if meta.get("version") != version:
        return False
    expected_sha = meta.get("sha256")
    expected_bytes = meta.get("bytes")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64:
        return False
    try:
        if not isinstance(expected_bytes, int) or os.path.getsize(target_path) != expected_bytes:
            return False
        return sha256_file(target_path) == expected_sha
    except OSError:
        return False


def ensure_harmony_for_net10(
    lib_dir: str,
    version: str = DEFAULT_HARMONY_NET10_VERSION,
    *,
    max_urllib_attempts: int = 3,
    timeout: float = 60.0,
    retry_delay: float = 1.5,
) -> Dict[str, Any]:
    """Ensure `<lib_dir>/0Harmony.dll` supports CoreCLR 10 (`Lib.Harmony >= 2.4.3`)."""
    target = os.path.join(os.path.abspath(lib_dir), "0Harmony.dll")
    marker = os.path.join(os.path.abspath(lib_dir), f".harmony_net10_{version}.ok")
    if os.path.isfile(marker) and os.path.isfile(target) and _marker_matches_target(marker, target, version):
        return {"updated": False, "version": version, "path": target, "reason": "cached"}
    if os.path.isfile(target):
        with open(target, "rb") as fp:
            raw = fp.read()
        if version.encode("ascii") in raw and b"net10.0" in raw:
            return {"updated": False, "version": version, "path": target, "reason": "already_net10"}

    url = f"https://api.nuget.org/v3-flatcontainer/lib.harmony/{version}/lib.harmony.{version}.nupkg"
    attempts = max(1, int(max_urllib_attempts))
    dll_bytes: Optional[bytes] = None
    transport = "urllib"
    last_urllib_err: Optional[Exception] = None

    for attempt in range(1, attempts + 1):
        try:
            nupkg_bytes = _read_url_chunked(url, timeout=timeout)
            dll_bytes = _extract_harmony_net10_dll(nupkg_bytes, version)
            transport = "urllib"
            break
        except (
            http.client.HTTPException,
            urllib.error.URLError,
            TimeoutError,
            OSError,
            zipfile.BadZipFile,
            zlib.error,
            EOFError,
        ) as exc:
            last_urllib_err = exc
            if attempt < attempts and retry_delay > 0:
                time.sleep(retry_delay * attempt)

    if dll_bytes is None:
        try:
            nupkg_bytes = _download_with_curl(url, timeout=max(180.0, timeout))
            dll_bytes = _extract_harmony_net10_dll(nupkg_bytes, version)
            transport = "curl"
        except Exception as curl_exc:
            raise RuntimeError(
                f"Failed to download Lib.Harmony {version} from {url} "
                f"(urllib after {attempts} attempts: {last_urllib_err}; curl fallback: {curl_exc})"
            ) from curl_exc

    tmp = target + ".tmp"
    with open(tmp, "wb") as fp:
        fp.write(dll_bytes)
    os.replace(tmp, target)
    digest = hashlib.sha256(dll_bytes).hexdigest()
    marker_payload = {"version": version, "bytes": len(dll_bytes), "sha256": digest}
    with open(marker, "w", encoding="utf-8") as fp:
        json.dump(marker_payload, fp)
        fp.write("\n")
    return {
        "updated": True,
        "version": version,
        "bytes": len(dll_bytes),
        "sha256": digest,
        "path": target,
        "transport": transport,
    }


def verify_runtime_bundle(archive_path: str, build_id: str = "v0.115.0") -> Dict[str, Any]:
    """Verify safety and completeness of a packed cloud runtime archive."""
    names: List[str] = []
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name
            if name.startswith("/") or ".." in name.split("/"):
                raise ValueError(f"Unsafe archive member path: {name}")
            if not name.startswith(".local/"):
                raise ValueError(f"Archive member escapes .local/ git-ignored subtree: {name}")
            base = os.path.basename(name)
            if base in FORBIDDEN_BASENAMES or base.endswith(".pdb"):
                raise ValueError(f"Forbidden file inside archive: {name}")
            names.append(name)

    name_set = set(names)
    required = [
        f".local/catalog_{build_id}.json",
        ".local/sim_vendor/sts2-cli/lib/sts2.dll",
        ".local/cloud_runtime_manifest.json",
    ] + [
        f".local/sim_vendor/sts2-cli/src/Sts2Headless/bin/Release/net9.0/{f}"
        for f in MANAGED_HEADLESS_FILES
    ]
    missing = [r for r in required if r not in name_set]
    if missing:
        raise ValueError("Archive missing required entries: " + ", ".join(missing))
    has_eng = any(n.startswith(".local/sim_vendor/sts2-cli/localization_eng/") and n.endswith(".json") for n in names)
    if not has_eng:
        raise ValueError("Archive missing localization_eng JSON tables")
    return {
        "ok": True,
        "member_count": len(names),
        "archive_bytes": os.path.getsize(archive_path),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pack private STS2 headless runtime bundle (.tar.gz) for Linux/Cloud sampling."
    )
    parser.add_argument("--build-id", default="v0.115.0")
    parser.add_argument("--sim-root", default="", help="Override path to sts2-cli root")
    parser.add_argument("--catalog", default="", help="Override path to catalog_<build_id>.json")
    parser.add_argument(
        "--output",
        default="",
        help="Output .tar.gz path (default: .local/export/sts2_cloud_runtime_<build_id>.tar.gz)",
    )
    parser.add_argument("--dry-run", action="store_true", help="List files and sizes without writing archive")
    parser.add_argument("--verify", default="", help="Verify an existing runtime .tar.gz archive")
    parser.add_argument("--align-host-arch", default="", help="Align a pure-IL PE32+ DLL's Machine header to host/target arch")
    parser.add_argument("--target-arch", default="", help="Optional explicit arch for --align-host-arch (x64 | arm64)")
    parser.add_argument("--ensure-harmony-net10", default="", help="Ensure <lib_dir>/0Harmony.dll supports .NET 10 (fetches NuGet Lib.Harmony 2.4.3)")
    args = parser.parse_args(argv)

    if args.align_host_arch:
        res = align_pe_arch_for_host(args.align_host_arch, target_arch=args.target_arch or None)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.ensure_harmony_net10:
        res = ensure_harmony_for_net10(args.ensure_harmony_net10)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.verify:
        res = verify_runtime_bundle(args.verify, build_id=args.build_id)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    output_path = args.output or os.path.join(
        PROJECT_DIR, ".local", "export", f"sts2_cloud_runtime_{args.build_id}.tar.gz"
    )
    if args.dry_run:
        entries = collect_runtime_entries(
            project_dir=PROJECT_DIR,
            sim_root=args.sim_root or None,
            build_id=args.build_id,
            catalog_path=args.catalog or None,
        )
        total = sum(os.path.getsize(src) for src, _ in entries)
        print(f"[dry-run] {len(entries)} files, {total / (1024 * 1024):.2f} MB uncompressed -> {output_path}")
        for src, arc in entries:
            print(f"  {os.path.getsize(src):10d}  {arc}")
        return 0

    manifest = pack_runtime_bundle(
        output_path,
        project_dir=PROJECT_DIR,
        sim_root=args.sim_root or None,
        build_id=args.build_id,
        catalog_path=args.catalog or None,
    )
    verify_runtime_bundle(output_path, build_id=args.build_id)
    print(
        f"[pack_cloud_runtime] OK -> {manifest['archive_path']}\n"
        f"  files={manifest['file_count']} "
        f"raw={manifest['total_uncompressed_bytes'] / (1024 * 1024):.2f} MB "
        f"compressed={manifest['archive_bytes'] / (1024 * 1024):.2f} MB\n"
        f"  archive_sha256={manifest['archive_sha256']}\n"
        f"  sts2_dll_sha256={manifest['sts2_dll_sha256']}\n"
        f"  NOTE: Keep this archive private — NEVER commit it to Git."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
