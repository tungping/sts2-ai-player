"""Focused offline unit tests for the cloud headless sampling runtime kit."""

from __future__ import annotations

import http.client
import io
import os
import struct
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import headless_sampler, pack_cloud_runtime  # noqa: E402


class TestHeadlessSamplerCloudSupport(unittest.TestCase):
    def test_find_dotnet_accepts_runtime_only_net9_host(self):
        calls = []

        def fake_run(cmd, capture_output=True, text=True, timeout=5):
            calls.append(cmd)
            res = mock.MagicMock()
            if cmd[0] == "/opt/net9-runtime/dotnet" and cmd[1] == "--list-runtimes":
                res.returncode = 0
                res.stdout = "Microsoft.NETCore.App 9.0.4 [/opt/net9-runtime/shared/Microsoft.NETCore.App]\n"
                res.stderr = ""
                return res
            res.returncode = 1
            res.stdout = ""
            res.stderr = "No SDK installed"
            return res

        with mock.patch.dict(os.environ, {"STS2_DOTNET_BIN": "/opt/net9-runtime/dotnet"}, clear=False):
            with mock.patch.object(headless_sampler.subprocess, "run", side_effect=fake_run):
                found = headless_sampler.find_dotnet()

        self.assertEqual(found, "/opt/net9-runtime/dotnet")
        self.assertTrue(any(c == ["/opt/net9-runtime/dotnet", "--list-runtimes"] for c in calls))

    def test_find_dotnet_prefers_net9_over_older_runtime(self):
        def fake_run(cmd, capture_output=True, text=True, timeout=5):
            res = mock.MagicMock()
            if cmd[1] == "--list-runtimes":
                res.returncode = 0
                if cmd[0] == "/old/dotnet":
                    res.stdout = "Microsoft.NETCore.App 8.0.10 [/old/shared]\n"
                elif cmd[0].endswith(".dotnet/dotnet"):
                    res.stdout = "Microsoft.NETCore.App 9.0.3 [/home/user/.dotnet/shared]\n"
                else:
                    res.returncode = 1
                    res.stdout = ""
                res.stderr = ""
                return res
            res.returncode = 1
            res.stdout = ""
            res.stderr = ""
            return res

        with mock.patch.dict(os.environ, {"STS2_DOTNET_BIN": "/old/dotnet", "DOTNET_ROOT": ""}, clear=False):
            with mock.patch.object(headless_sampler.subprocess, "run", side_effect=fake_run):
                found = headless_sampler.find_dotnet()

        self.assertTrue(found.endswith(".dotnet/dotnet"))

    def test_find_dotnet_honors_explicit_net10_runtime(self):
        def fake_run(cmd, capture_output=True, text=True, timeout=5):
            res = mock.MagicMock()
            if cmd[1] == "--list-runtimes":
                res.returncode = 0
                if cmd[0] == "/root/.dotnet10/dotnet":
                    res.stdout = "Microsoft.NETCore.App 10.0.16 [/root/.dotnet10/shared/Microsoft.NETCore.App]\n"
                else:
                    res.stdout = "Microsoft.NETCore.App 9.0.23 [/root/.dotnet/shared/Microsoft.NETCore.App]\n"
                res.stderr = ""
                return res
            res.returncode = 1
            res.stdout = ""
            res.stderr = ""
            return res

        with mock.patch.object(headless_sampler.subprocess, "run", side_effect=fake_run):
            found = headless_sampler.find_dotnet("/root/.dotnet10/dotnet")

        self.assertEqual(found, "/root/.dotnet10/dotnet")

    def test_headless_process_reports_stderr_tail_on_eof(self):
        proc = headless_sampler.HeadlessProcess(
            sys.executable,
            "-c",
            timeout_sec=3.0,
        )
        # Replace directly with a tiny python snippet that writes to stderr and exits non-zero
        proc.close()
        with mock.patch.object(
            headless_sampler.subprocess,
            "Popen",
            wraps=headless_sampler.subprocess.Popen,
        ):
            bad = headless_sampler.HeadlessProcess.__new__(headless_sampler.HeadlessProcess)
            bad.timeout_sec = 3.0
            bad.proc = headless_sampler.subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stderr.write('boom: missing runtime\\n'); sys.exit(42)"],
                stdin=headless_sampler.subprocess.PIPE,
                stdout=headless_sampler.subprocess.PIPE,
                stderr=headless_sampler.subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            bad._q = headless_sampler.queue.Queue()
            bad._stderr_tail = headless_sampler.deque(maxlen=20)
            bad._reader = headless_sampler.threading.Thread(target=bad._read_stdout, daemon=True)
            bad._stderr_reader = headless_sampler.threading.Thread(target=bad._read_stderr, daemon=True)
            bad._reader.start()
            bad._stderr_reader.start()
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    bad.read_json()
                self.assertIn("rc=42", str(ctx.exception))
                self.assertIn("boom: missing runtime", str(ctx.exception))
            finally:
                bad.close()


class TestPackCloudRuntime(unittest.TestCase):
    def _make_fake_runtime_tree(self, root: str) -> str:
        local_dir = os.path.join(root, ".local")
        sim_root = os.path.join(local_dir, "sim_vendor", "sts2-cli")
        lib_dir = os.path.join(sim_root, "lib")
        bin_dir = os.path.join(sim_root, "src", "Sts2Headless", "bin", "Release", "net9.0")
        loc_eng = os.path.join(sim_root, "localization_eng")
        loc_zhs = os.path.join(sim_root, "localization_zhs")
        for d in (lib_dir, bin_dir, loc_eng, loc_zhs):
            os.makedirs(d, exist_ok=True)

        with open(os.path.join(local_dir, "catalog_v0.115.0.json"), "w", encoding="utf-8") as fp:
            fp.write('{"build_id":"v0.115.0","cards":[]}\n')
        for fname in ("sts2.dll", "0Harmony.dll", "sts2.dll.original"):
            with open(os.path.join(lib_dir, fname), "wb") as fp:
                fp.write(b"MZ_FAKE_" + fname.encode("ascii"))
        for fname in (
            "Sts2Headless.dll",
            "GodotSharp.dll",
            "Sts2Headless.deps.json",
            "Sts2Headless.runtimeconfig.json",
            "Sts2Headless",
            "Sts2Headless.pdb",
        ):
            with open(os.path.join(bin_dir, fname), "wb") as fp:
                fp.write(b"FAKE_" + fname.encode("ascii"))
        with open(os.path.join(loc_eng, "cards.json"), "w", encoding="utf-8") as fp:
            fp.write('{"STRIKE.title":"Strike"}\n')
        with open(os.path.join(loc_zhs, "cards.json"), "w", encoding="utf-8") as fp:
            fp.write('{"STRIKE.title":"打击"}\n')
        return sim_root

    def test_pack_excludes_backup_and_native_apphost_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_fake_runtime_tree(tmp)
            out_tgz = os.path.join(tmp, ".local", "export", "bundle.tar.gz")
            manifest = pack_cloud_runtime.pack_runtime_bundle(out_tgz, project_dir=tmp, build_id="v0.115.0")
            self.assertEqual(manifest["build_id"], "v0.115.0")
            paths = {f["path"] for f in manifest["files"]}
            self.assertIn(".local/catalog_v0.115.0.json", paths)
            self.assertIn(".local/sim_vendor/sts2-cli/lib/sts2.dll", paths)
            self.assertIn(".local/sim_vendor/sts2-cli/lib/0Harmony.dll", paths)
            self.assertIn(".local/sim_vendor/sts2-cli/localization_eng/cards.json", paths)
            self.assertIn(".local/sim_vendor/sts2-cli/localization_zhs/cards.json", paths)
            self.assertNotIn(".local/sim_vendor/sts2-cli/lib/sts2.dll.original", paths)
            self.assertNotIn(".local/sim_vendor/sts2-cli/src/Sts2Headless/bin/Release/net9.0/Sts2Headless", paths)
            self.assertNotIn(".local/sim_vendor/sts2-cli/src/Sts2Headless/bin/Release/net9.0/Sts2Headless.pdb", paths)

            v = pack_cloud_runtime.verify_runtime_bundle(out_tgz, build_id="v0.115.0")
            self.assertTrue(v["ok"])

    def test_verify_rejects_archive_outside_local_or_forbidden_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_tgz = os.path.join(tmp, "bad.tar.gz")
            with tarfile.open(bad_tgz, "w:gz") as tf:
                data = b"oops"
                ti = tarfile.TarInfo(name="sts2_auto/injected.py")
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            with self.assertRaises(ValueError):
                pack_cloud_runtime.verify_runtime_bundle(bad_tgz, build_id="v0.115.0")

    def _make_synthetic_pe32plus(self, path: str, *, machine: int, cor_flags: int = 1, r2r_rva: int = 0) -> None:
        buf = bytearray(0x400)
        buf[0:2] = b"MZ"
        pe_off = 0x80
        struct.pack_into("<I", buf, 0x3C, pe_off)
        buf[pe_off:pe_off + 4] = b"PE\x00\x00"
        struct.pack_into("<H", buf, pe_off + 4, machine)
        struct.pack_into("<H", buf, pe_off + 6, 1)  # 1 section
        struct.pack_into("<H", buf, pe_off + 20, 240)  # optional header size (PE32+)
        struct.pack_into("<H", buf, pe_off + 24, 0x020B)  # PE32+
        struct.pack_into("<I", buf, pe_off + 24 + 64, 0)  # checksum = 0
        # CLR data directory at opt + 224 -> RVA 0x2000, size 0x48
        struct.pack_into("<II", buf, pe_off + 24 + 224, 0x2000, 0x48)
        # Section header at pe_off + 24 + 240 = 0x188: maps RVA 0x2000 -> file offset 0x200
        sec_off = pe_off + 24 + 240
        struct.pack_into("<IIII", buf, sec_off + 8, 0x100, 0x2000, 0x100, 0x200)
        # CLR header at file offset 0x200
        struct.pack_into("<I", buf, 0x200 + 16, cor_flags)
        struct.pack_into("<II", buf, 0x200 + 64, r2r_rva, 0)
        with open(path, "wb") as fp:
            fp.write(buf)

    def test_align_pe_arch_retargets_pure_il_and_blocks_native_r2r(self):
        with tempfile.TemporaryDirectory() as tmp:
            dll = os.path.join(tmp, "sts2.dll")
            self._make_synthetic_pe32plus(dll, machine=pack_cloud_runtime.PE_MACHINE_ARM64, cor_flags=1, r2r_rva=0)
            res = pack_cloud_runtime.align_pe_arch_for_host(dll, target_arch="x64")
            self.assertTrue(res["changed"])
            self.assertEqual(res["before_machine"], "0xaa64")
            self.assertEqual(res["after_machine"], "0x8664")
            # Second call is a no-op
            res2 = pack_cloud_runtime.align_pe_arch_for_host(dll, target_arch="x64")
            self.assertFalse(res2["changed"])
            # Rejects ReadyToRun native assembly
            bad = os.path.join(tmp, "r2r.dll")
            self._make_synthetic_pe32plus(bad, machine=pack_cloud_runtime.PE_MACHINE_ARM64, cor_flags=1, r2r_rva=0x4000)
            with self.assertRaises(ValueError):
                pack_cloud_runtime.align_pe_arch_for_host(bad, target_arch="x64")

    def _make_synthetic_harmony_nupkg(self, dll_payload: bytes) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("lib/net10.0/0Harmony.dll", dll_payload)
        return buf.getvalue()

    def test_ensure_harmony_retries_on_incomplete_read_and_truncated_length(self):
        payload = b"MZ_HARMONY_2.4.3_net10.0_PAYLOAD"
        nupkg = self._make_synthetic_harmony_nupkg(payload)

        class _FakeResp:
            def __init__(self, chunks, content_length=None, raise_exc=None):
                self._chunks = list(chunks)
                self._raise = raise_exc
                self.headers = {} if content_length is None else {"Content-Length": str(content_length)}

            def read(self, _n=-1):
                if self._chunks:
                    return self._chunks.pop(0)
                if self._raise is not None:
                    raise self._raise
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        responses = [
            _FakeResp([nupkg[:10]], raise_exc=http.client.IncompleteRead(nupkg[:10], len(nupkg) - 10)),
            _FakeResp([nupkg[:20]], content_length=len(nupkg)),  # truncated vs Content-Length
            _FakeResp([nupkg[:32], nupkg[32:]], content_length=len(nupkg)),  # valid chunked response
        ]
        call_count = 0

        def fake_urlopen(_req, timeout=60):
            nonlocal call_count
            call_count += 1
            return responses.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(pack_cloud_runtime.urllib.request, "urlopen", side_effect=fake_urlopen):
                res = pack_cloud_runtime.ensure_harmony_for_net10(tmp, retry_delay=0.0)
            self.assertTrue(res["updated"])
            self.assertEqual(res["transport"], "urllib")
            self.assertEqual(call_count, 3)
            with open(os.path.join(tmp, "0Harmony.dll"), "rb") as fp:
                self.assertEqual(fp.read(), payload)
            # Second call hits cache marker without network access
            res_cached = pack_cloud_runtime.ensure_harmony_for_net10(tmp, retry_delay=0.0)
            self.assertFalse(res_cached["updated"])
            self.assertEqual(res_cached["reason"], "cached")

            # Simulate tar -xzf overwriting 0Harmony.dll with an older build while leaving marker behind
            with open(os.path.join(tmp, "0Harmony.dll"), "wb") as fp:
                fp.write(b"MZ_OLD_NET9_HARMONY")
            responses.append(_FakeResp([nupkg], content_length=len(nupkg)))
            with mock.patch.object(pack_cloud_runtime.urllib.request, "urlopen", side_effect=fake_urlopen):
                res_repaired = pack_cloud_runtime.ensure_harmony_for_net10(tmp, retry_delay=0.0)
            self.assertTrue(res_repaired["updated"])
            with open(os.path.join(tmp, "0Harmony.dll"), "rb") as fp:
                self.assertEqual(fp.read(), payload)

            # Simulate legacy plain-text marker file without SHA-256
            marker = os.path.join(tmp, f".harmony_net10_{pack_cloud_runtime.DEFAULT_HARMONY_NET10_VERSION}.ok")
            with open(os.path.join(tmp, "0Harmony.dll"), "wb") as fp:
                fp.write(b"MZ_OLD_NET9_HARMONY")
            with open(marker, "w", encoding="utf-8") as fp:
                fp.write(f"{pack_cloud_runtime.DEFAULT_HARMONY_NET10_VERSION}\n")
            responses.append(_FakeResp([nupkg], content_length=len(nupkg)))
            with mock.patch.object(pack_cloud_runtime.urllib.request, "urlopen", side_effect=fake_urlopen):
                res_legacy = pack_cloud_runtime.ensure_harmony_for_net10(tmp, retry_delay=0.0)
            self.assertTrue(res_legacy["updated"])

    def test_ensure_harmony_falls_back_to_curl_after_urllib_failures(self):
        payload = b"MZ_CURL_FALLBACK_2.4.3_net10.0"
        nupkg = self._make_synthetic_harmony_nupkg(payload)

        def failing_urlopen(_req, timeout=60):
            raise http.client.IncompleteRead(b"partial", 14000000)

        def fake_curl_run(cmd, capture_output=True, text=True, check=False):
            out_idx = cmd.index("-o") + 1
            with open(cmd[out_idx], "wb") as fp:
                fp.write(nupkg)
            r = mock.MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(pack_cloud_runtime.urllib.request, "urlopen", side_effect=failing_urlopen), \
                 mock.patch.object(pack_cloud_runtime.shutil, "which", return_value="/usr/bin/curl"), \
                 mock.patch.object(pack_cloud_runtime.subprocess, "run", side_effect=fake_curl_run) as run_mock:
                res = pack_cloud_runtime.ensure_harmony_for_net10(tmp, max_urllib_attempts=2, retry_delay=0.0)
            self.assertTrue(res["updated"])
            self.assertEqual(res["transport"], "curl")
            self.assertEqual(run_mock.call_count, 1)
            with open(os.path.join(tmp, "0Harmony.dll"), "rb") as fp:
                self.assertEqual(fp.read(), payload)

    def test_ensure_harmony_raises_combined_error_if_urllib_and_curl_both_fail(self):
        def failing_urlopen(_req, timeout=60):
            raise http.client.IncompleteRead(b"partial", 100)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(pack_cloud_runtime.urllib.request, "urlopen", side_effect=failing_urlopen), \
                 mock.patch.object(pack_cloud_runtime.shutil, "which", return_value=None):
                with self.assertRaises(RuntimeError) as ctx:
                    pack_cloud_runtime.ensure_harmony_for_net10(tmp, max_urllib_attempts=2, retry_delay=0.0)
            self.assertIn("urllib after 2 attempts", str(ctx.exception))
            self.assertIn("curl fallback", str(ctx.exception))
            self.assertFalse(os.path.exists(os.path.join(tmp, "0Harmony.dll")))

    def test_persistent_worker_sim_reuses_and_recycles_cleanly(self):
        created = []

        class FakeProc:
            def __init__(self):
                self.alive = True
                self.closed = False
                self.proc = self
                self.timeout_sec = 25.0

            def poll(self):
                return None if self.alive else 0

            def read_json(self):
                return {"type": "ready"}

            def close(self):
                self.alive = False
                self.closed = True

        def fake_ctor(_dotnet, _dll, timeout_sec=25.0):
            p = FakeProc()
            p.timeout_sec = timeout_sec
            created.append(p)
            return p

        headless_sampler._close_worker_sim()
        try:
            with mock.patch.object(headless_sampler, "HeadlessProcess", side_effect=fake_ctor):
                s1, r1 = headless_sampler._acquire_worker_sim("dotnet", "sim.dll", 25.0, recycle_every=2)
                self.assertFalse(r1)
                headless_sampler._WORKER_SIM_RUNS += 1

                s2, r2 = headless_sampler._acquire_worker_sim("dotnet", "sim.dll", 25.0, recycle_every=2)
                self.assertTrue(r2)
                self.assertIs(s1, s2)
                headless_sampler._WORKER_SIM_RUNS += 1

                # Reached recycle_every=2 -> closes old proc and spawns fresh one
                s3, r3 = headless_sampler._acquire_worker_sim("dotnet", "sim.dll", 25.0, recycle_every=2)
                self.assertFalse(r3)
                self.assertIsNot(s1, s3)
                self.assertTrue(s1.closed)
                self.assertEqual(len(created), 2)
        finally:
            headless_sampler._close_worker_sim()
            self.assertTrue(all(p.closed for p in created))


if __name__ == "__main__":
    unittest.main()
