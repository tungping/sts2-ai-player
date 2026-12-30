#!/usr/bin/env python3
"""
Client & verification harness for Sts2Headless OS-fork(2) + fair-play CombatResampler.

Design adapted from YuuLuo/spirenet (`SpireHost.Search`):
  - Parent runs `Sts2Headless.dll` with `DOTNET_EnableWriteXorExecute=0` and
    `DOTNET_TieredCompilation=0` (Linux only) and stays at the live combat decision.
  - `fork_serve` spawns N copy-on-write child processes, each running
    `CombatResampler.Resample` (canonical sort + UnstableShuffle on unpinned draw slice,
    in-place RNG reseeding preserving STS2 Odds._rng aliasing), verifying an unchanged
    public-state fingerprint, then connecting to an AF_UNIX socket managed by Python.
  - Python steps all children using any policy callable (`fn(state) -> cmd_dict`),
    supports early abort (`quit` / SIGKILL), and summarizes CRN paired deltas.

Note: `fork_serve` is Linux-only (cloud Ubuntu VM / Linux host). On macOS/Windows,
`--selftest` verifies `CombatResampler` schema reflection, canonical permutation
invariance, known_top/known_bottom pinning, and fair-play refusal gates directly
against the real `sts2.dll`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DLL = os.path.join(
    PROJECT_DIR,
    ".local",
    "sim_vendor",
    "sts2-cli",
    "src",
    "Sts2Headless",
    "bin",
    "Release",
    "net9.0",
    "Sts2Headless.dll",
)
DEFAULT_LIB = os.path.join(PROJECT_DIR, ".local", "sim_vendor", "sts2-cli", "lib")


@dataclass
class RolloutOutcome:
    index: int
    child_pid: int
    seed: int
    outcome: str  # "won" | "wiped" | "a4_truncated" | "aborted" | "truncated" | "error"
    hp_start: int = 0
    hp_end: int = 0
    hp_delta: int = 0
    rounds: int = 0
    steps: int = 0
    error: str = ""
    resample: Dict[str, Any] = field(default_factory=dict)
    est_win: Optional[float] = None
    est_hp_loss: Optional[float] = None

    @property
    def hp_loss(self) -> int:
        return max(0, self.hp_start - self.hp_end)

    @property
    def eff_win(self) -> float:
        if self.est_win is not None:
            return float(self.est_win)
        return 1.0 if self.outcome == "won" else 0.0

    @property
    def eff_hp_loss(self) -> float:
        if self.est_hp_loss is not None:
            return float(self.est_hp_loss)
        return float(self.hp_loss)


def summarize_rollouts(outcomes: Sequence[RolloutOutcome]) -> Dict[str, Any]:
    n = len(outcomes)
    if n == 0:
        return {"n": 0, "win_rate": 0.0, "win_se": 0.0, "mean_hp_loss": 0.0, "hp_loss_se": 0.0, "mean_rounds": 0.0, "a4_truncated": 0, "errors": 0}
    wins = sum(1 for o in outcomes if o.outcome == "won")
    wiped = sum(1 for o in outcomes if o.outcome == "wiped")
    a4_trunc = sum(1 for o in outcomes if o.outcome == "a4_truncated")
    aborted = sum(1 for o in outcomes if o.outcome == "aborted")
    truncated = sum(1 for o in outcomes if o.outcome == "truncated")
    errs = sum(1 for o in outcomes if o.outcome == "error")
    losses = [o.eff_hp_loss for o in outcomes]
    rounds = [float(o.rounds) for o in outcomes]
    p = sum(o.eff_win for o in outcomes) / float(n)
    mean_loss = sum(losses) / float(n)
    mean_rounds = sum(rounds) / float(n)
    if n > 1:
        var_loss = sum((x - mean_loss) ** 2 for x in losses) / float(n - 1)
        loss_se = math.sqrt(var_loss / float(n))
    else:
        loss_se = 0.0
    win_se = math.sqrt(max(0.0, p * (1.0 - p)) / float(n)) if n > 0 else 0.0
    return {
        "n": n,
        "wins": wins,
        "wiped": wiped,
        "a4_truncated": a4_trunc,
        "aborted": aborted,
        "truncated": truncated,
        "errors": errs,
        "win_rate": round(p, 4),
        "win_se": round(win_se, 4),
        "mean_hp_loss": round(mean_loss, 3),
        "hp_loss_se": round(loss_se, 3),
        "mean_rounds": round(mean_rounds, 2),
    }


def paired_delta(base: Sequence[RolloutOutcome], cand: Sequence[RolloutOutcome]) -> Dict[str, Any]:
    """Compare two candidate rollouts paired by common random numbers (seed)."""
    by_seed_b = {o.seed: o for o in base}
    by_seed_c = {o.seed: o for o in cand}
    shared = sorted(set(by_seed_b.keys()) & set(by_seed_c.keys()))
    n = len(shared)
    if n == 0:
        return {"n": 0, "win_delta": 0.0, "hp_loss_delta": 0.0, "hp_loss_se": 0.0, "t": 0.0}
    w_diffs = [by_seed_c[s].eff_win - by_seed_b[s].eff_win for s in shared]
    h_diffs = [by_seed_c[s].eff_hp_loss - by_seed_b[s].eff_hp_loss for s in shared]
    mean_w = sum(w_diffs) / float(n)
    mean_h = sum(h_diffs) / float(n)
    if n > 1:
        var_h = sum((d - mean_h) ** 2 for d in h_diffs) / float(n - 1)
        se_h = math.sqrt(var_h / float(n))
    else:
        se_h = 0.0
    t_h = (mean_h / se_h) if se_h > 1e-9 else 0.0
    return {
        "n": n,
        "win_delta": round(mean_w, 4),
        "hp_loss_delta": round(mean_h, 3),
        "hp_loss_se": round(se_h, 3),
        "t": round(t_h, 2),
    }


def _default_simple_policy(state: Dict[str, Any]) -> Dict[str, Any]:
    """Minimal safe policy for selftest: play first playable card, else end_turn."""
    dec = state.get("decision", "")
    if dec == "card_select":
        return {"cmd": "action", "action": "select_cards", "args": {"indices": "0"}}
    if dec == "bundle_select":
        return {"cmd": "action", "action": "select_bundle", "args": {"bundle_index": 0}}
    if dec != "combat_play":
        return {"cmd": "quit"}
    energy = int(state.get("energy", 0))
    hand = state.get("hand") or []
    enemies = [e for e in (state.get("enemies") or []) if int(e.get("hp", 0)) > 0]
    for i, card in enumerate(hand):
        cost = int(card.get("cost", 99))
        if card.get("can_play") is False or card.get("playable") is False:
            continue
        if cost <= energy:
            args: Dict[str, Any] = {"card_index": i}
            tt = str(card.get("target_type") or card.get("target") or "")
            if tt == "AnyEnemy" or (enemies and len(enemies) > 1 and tt != "AllEnemies" and card.get("type") == "Attack"):
                args["target_index"] = 0
            return {"cmd": "action", "action": "play_card", "args": args}
    return {"cmd": "action", "action": "end_turn"}


class ForkHeadlessClient:
    """Manages one Sts2Headless.dll parent process with optional Linux fork_serve support."""

    def __init__(
        self,
        *,
        dll_path: str = DEFAULT_DLL,
        lib_dir: str = DEFAULT_LIB,
        dotnet_bin: str = "dotnet",
        fork_env: bool = True,
        allow_exact_fork: bool = False,
        timeout_sec: float = 20.0,
    ) -> None:
        self.dll_path = dll_path
        self.lib_dir = lib_dir
        self.dotnet_bin = dotnet_bin
        self.fork_env = fork_env
        self.allow_exact_fork = allow_exact_fork
        self.timeout_sec = timeout_sec
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self._buf = bytearray()
        self._stderr_thread: Optional[threading.Thread] = None
        self.startup_warnings: List[str] = []

    def _drain_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        emitted = 0
        try:
            for raw in proc.stderr:
                if not isinstance(raw, (bytes, bytearray)):
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\n")
                if any(
                    tok in line
                    for tok in ("Failed to patch", "CoreCLR version", "InitLocManager failed", "[FATAL]")
                ):
                    if len(self.startup_warnings) < 20:
                        self.startup_warnings.append(line)
                    if emitted < 10:
                        emitted += 1
                        print(f"[fork_host_warn] {line}", file=sys.stderr, flush=True)
        except Exception:
            pass

    def start(self) -> Dict[str, Any]:
        env = os.environ.copy()
        env["STS2_LIB"] = self.lib_dir
        if self.fork_env:
            env["DOTNET_EnableWriteXorExecute"] = "0"
            env["DOTNET_TieredCompilation"] = "0"
            # Disable background/server GC so Linux fork(2) cannot inherit a dead BGC thread or futex lock.
            env["DOTNET_gcConcurrent"] = "0"
            env["DOTNET_gcServer"] = "0"
        if self.allow_exact_fork:
            env["STS2_ALLOW_EXACT_FORK"] = "1"
        self.startup_warnings = []
        self.proc = subprocess.Popen(
            [self.dotnet_bin, self.dll_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        if self.proc.stderr is not None:
            self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
            self._stderr_thread.start()
        return self._read_json()

    def close(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                self.send({"cmd": "quit"})
                self.proc.wait(timeout=3.0)
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
            except Exception:
                pass
        finally:
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=0.5)
                self._stderr_thread = None
            self.proc = None

    def __enter__(self) -> "ForkHeadlessClient":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _read_json(self) -> Dict[str, Any]:
        assert self.proc is not None and self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + self.timeout_sec
        while True:
            nl = self._buf.find(b"\n")
            if nl >= 0:
                raw = bytes(self._buf[:nl]).strip()
                del self._buf[: nl + 1]
                if not raw or not raw.startswith(b"{"):
                    continue
                return json.loads(raw.decode("utf-8"))
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"Timed out waiting for Sts2Headless response ({self.timeout_sec}s)")
            rlist, _, _ = select.select([fd], [], [], rem)
            if not rlist:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise RuntimeError("Sts2Headless closed stdout unexpectedly")
            self._buf.extend(chunk)

    def send(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        assert self.proc is not None and self.proc.stdin is not None
        payload = (json.dumps(cmd, separators=(",", ":")) + "\n").encode("utf-8")
        self.proc.stdin.write(payload)
        self.proc.stdin.flush()
        return self._read_json()

    def run_fork_rollouts(
        self,
        seeds: Sequence[int],
        policy_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
        *,
        mode: str = "resample",
        known_top: int = 0,
        known_bottom: int = 0,
        max_steps_per_child: int = 400,
        tag: int = 1,
        accept_timeout_sec: float = 15.0,
        io_timeout_sec: float = 30.0,
    ) -> Tuple[List[RolloutOutcome], Dict[str, Any]]:
        """Fork N worlds at current combat state, drive them concurrently via AF_UNIX, return outcomes + timing."""
        t0 = time.perf_counter()
        n = len(seeds)
        if n < 1:
            return [], {"n": 0}

        with tempfile.TemporaryDirectory(prefix="sts2_fk_") as tmpdir:
            sock_path = os.path.join(tmpdir, "s.sock")
            if len(sock_path.encode("utf-8")) > 107:
                raise ValueError(f"AF_UNIX path exceeds 107 bytes: {sock_path}")

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(sock_path)
                srv.listen(min(256, max(16, n * 2)))
                srv.setblocking(False)

                fork_resp = self.send({
                    "cmd": "fork_serve",
                    "socket_path": sock_path,
                    "seeds": [int(s) for s in seeds],
                    "mode": mode,
                    "known_top": int(known_top),
                    "known_bottom": int(known_bottom),
                    "die_with_parent": True,
                    "tag": int(tag),
                })
                if fork_resp.get("type") != "forked":
                    raise RuntimeError(f"fork_serve failed: {fork_resp}")
                t_forked = time.perf_counter()
                child_pids: List[int] = list(fork_resp.get("child_pids") or [])

                # Event-driven multiplex over srv + all connected child sockets.
                conns: Dict[socket.socket, Dict[str, Any]] = {}
                outcomes: Dict[int, RolloutOutcome] = {}
                deadline = time.monotonic() + max(accept_timeout_sec, io_timeout_sec)

                try:
                    while len(outcomes) < n:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        wait_fds: List[socket.socket] = list(conns.keys())
                        if len(conns) + len(outcomes) < n:
                            wait_fds.append(srv)
                        if not wait_fds:
                            break
                        readable, _, _ = select.select(wait_fds, [], [], min(rem, 0.5))
                        for s in readable:
                            if s is srv:
                                while True:
                                    try:
                                        conn, _ = srv.accept()
                                    except BlockingIOError:
                                        break
                                    conn.setblocking(False)
                                    conns[conn] = {"buf": bytearray(), "index": -1, "seed": 0, "pid": 0, "steps": 0, "resample": {}}
                                continue

                            meta = conns.get(s)
                            if meta is None:
                                continue
                            try:
                                chunk = s.recv(65536)
                            except BlockingIOError:
                                continue
                            except OSError as exc:
                                idx = meta["index"]
                                if idx >= 0 and idx not in outcomes:
                                    outcomes[idx] = RolloutOutcome(
                                        index=idx, child_pid=meta["pid"], seed=meta["seed"],
                                        outcome="error", steps=meta["steps"], error=str(exc), resample=meta["resample"],
                                    )
                                conns.pop(s, None)
                                s.close()
                                continue
                            if not chunk:
                                idx = meta["index"]
                                if idx >= 0 and idx not in outcomes:
                                    outcomes[idx] = RolloutOutcome(
                                        index=idx, child_pid=meta["pid"], seed=meta["seed"],
                                        outcome="error", steps=meta["steps"], error="unexpected EOF", resample=meta["resample"],
                                    )
                                conns.pop(s, None)
                                s.close()
                                continue

                            meta["buf"].extend(chunk)
                            while True:
                                nl = meta["buf"].find(b"\n")
                                if nl < 0:
                                    break
                                line = bytes(meta["buf"][:nl])
                                del meta["buf"][: nl + 1]
                                msg = json.loads(line.decode("utf-8"))
                                mtype = msg.get("type", "")
                                if mtype == "fork_hello":
                                    meta["index"] = int(msg["index"])
                                    meta["seed"] = int(msg["seed"])
                                    meta["pid"] = int(msg["child_pid"])
                                    meta["resample"] = dict(msg.get("resample") or {})
                                    state = msg.get("state") or {}
                                elif mtype == "fight_end":
                                    idx = int(msg.get("index", meta["index"]))
                                    outcomes[idx] = RolloutOutcome(
                                        index=idx,
                                        child_pid=meta["pid"],
                                        seed=meta["seed"],
                                        outcome=str(msg.get("outcome", "error")),
                                        hp_start=int(msg.get("hp_start", 0)),
                                        hp_end=int(msg.get("hp_end", 0)),
                                        hp_delta=int(msg.get("hp_delta", 0)),
                                        rounds=int(msg.get("rounds", 0)),
                                        steps=meta["steps"],
                                        error=str(meta.get("last_err", "")),
                                        resample=meta["resample"],
                                    )
                                    conns.pop(s, None)
                                    s.close()
                                    break
                                elif mtype == "error":
                                    meta["last_err"] = str(msg.get("message", ""))
                                    cmd = {"cmd": "quit"}
                                    s.sendall((json.dumps(cmd, separators=(",", ":")) + "\n").encode("utf-8"))
                                    break
                                else:
                                    state = msg

                                if meta["steps"] >= max_steps_per_child:
                                    cmd = {"cmd": "quit"}
                                else:
                                    meta["steps"] += 1
                                    cmd = policy_fn(state)
                                s.sendall((json.dumps(cmd, separators=(",", ":")) + "\n").encode("utf-8"))
                finally:
                    # Ensure no orphaned sockets or lingering child processes remain.
                    for c in list(conns.keys()):
                        try:
                            c.close()
                        except Exception:
                            pass
                    for pid in child_pids:
                        if any(o.child_pid == pid for o in outcomes.values()):
                            continue
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        except OSError:
                            pass

                for i, s_val in enumerate(seeds):
                    if i not in outcomes:
                        pid = child_pids[i] if i < len(child_pids) else 0
                        outcomes[i] = RolloutOutcome(
                            index=i, child_pid=pid, seed=int(s_val), outcome="truncated", error="timeout",
                        )
            finally:
                srv.close()

        t_end = time.perf_counter()
        ordered = [outcomes[i] for i in range(n)]
        timing = {
            "n": n,
            "fork_ms": round((t_forked - t0) * 1000.0, 2),
            "fork_per_child_ms": round((t_forked - t0) * 1000.0 / n, 2),
            "total_ms": round((t_end - t0) * 1000.0, 2),
            "ms_per_fight": round((t_end - t0) * 1000.0 / n, 2),
            "fork_meta": fork_resp,
        }
        return ordered, timing


def _start_test_combat(cli: ForkHeadlessClient, *, seed: str = "FKTEST1") -> Dict[str, Any]:
    st = cli.send({"cmd": "start_run", "character": "Ironclad", "ascension": 10, "seed": seed})
    assert st.get("type") == "decision", f"start_run failed: {st}"
    if st.get("decision") == "event_choice":
        st = cli.send({"cmd": "action", "action": "choose_event", "args": {"option_index": 0}})
    st = cli.send({"cmd": "enter_room", "type": "monster"})
    assert st.get("decision") == "combat_play", f"enter_room failed: {st}"
    return st


def run_selftest(*, n_forks: int = 8, dotnet_bin: str = "dotnet") -> int:
    is_linux = platform.system() == "Linux"
    print(f"[selftest] platform={platform.system()} ({platform.machine()}) dll={DEFAULT_DLL}")
    if not os.path.isfile(DEFAULT_DLL):
        print(f"[selftest] ERROR: missing {DEFAULT_DLL}", file=sys.stderr)
        return 2

    with ForkHeadlessClient(dotnet_bin=dotnet_bin, fork_env=is_linux, allow_exact_fork=False) as cli:
        # 1. Fair-play refusal out of combat
        st0 = cli.send({"cmd": "start_run", "character": "Ironclad", "ascension": 10, "seed": "FKGATE1"})
        assert st0.get("type") == "decision"
        oob = cli.send({"cmd": "resample_combat", "seed": 1})
        assert oob.get("type") == "error", f"expected OOC refusal, got {oob}"

        # 2. Enter real combat & verify all CombatResampler reflection bindings
        st = _start_test_combat(cli, seed="FKTEST1")
        orig_pile = [c["id"] for c in (st.get("draw_pile") or [])]
        assert len(orig_pile) >= 3, f"expected draw pile >= 3, got {orig_pile}"

        # 3. Refuse mode=exact without STS2_ALLOW_EXACT_FORK=1
        exact_err = cli.send({"cmd": "resample_combat", "seed": 42, "mode": "exact"})
        assert exact_err.get("type") == "error", f"expected exact refusal, got {exact_err}"

        # 4. Schema self-check + permutation invariance + seed diversity
        r1 = cli.send({"cmd": "resample_combat", "seed": 123456789})
        assert r1.get("type") == "resample_result", f"resample_combat failed: {r1}"
        schema = r1.get("schema") or {}
        missing = [k for k, v in schema.items() if not v]
        print(f"[selftest] schema bindings: {len(schema) - len(missing)}/{len(schema)} ok; missing={missing}")
        assert not missing, f"Missing sts2.dll reflection bindings: {missing}"
        order_a = r1["resample"]["draw_order_ids"]
        print(f"[selftest] card_state_used={r1['resample']['card_state_used']} ties={r1['resample']['canonical_ties']} rngs=(p={r1['resample']['player_rngs_reseeded']}, r={r1['resample']['run_rngs_reseeded']}, m={r1['resample']['monster_rngs_reseeded']}, enc={r1['resample']['encounter_rng_reseeded']})")

        # Reverse draw pile then resample with SAME seed -> MUST yield identical order
        rev_ids = [c["id"].replace("CARD.", "") for c in reversed(r1["state"]["draw_pile"])]
        cli.send({"cmd": "set_draw_order", "cards": rev_ids})
        r2 = cli.send({"cmd": "resample_combat", "seed": 123456789})
        order_b = r2["resample"]["draw_order_ids"]
        assert order_a == order_b, f"canonical permutation invariance FAILED: {order_a} vs {order_b}"
        print("[selftest] canonical permutation invariance: PASS")

        # Known top/bottom pinning check
        cur_ids = [c["id"].replace("CARD.", "") for c in r2["state"]["draw_pile"]]
        pin_top, pin_bot = cur_ids[0], cur_ids[-1]
        r_pin = cli.send({"cmd": "resample_combat", "seed": 999888777, "known_top": 1, "known_bottom": 1})
        pin_order = [c["id"].replace("CARD.", "") for c in r_pin["state"]["draw_pile"]]
        assert pin_order[0] == pin_top and pin_order[-1] == pin_bot, f"pinning FAILED: {pin_order}"
        print("[selftest] known_top/known_bottom pinning: PASS")

        # Different seeds should produce different orders (with overwhelming probability for >=5 cards)
        orders_seen = set()
        for sd in range(100, 108):
            rx = cli.send({"cmd": "resample_combat", "seed": sd})
            orders_seen.add(tuple(rx["resample"]["draw_order_ids"]))
        print(f"[selftest] distinct orders across 8 seeds: {len(orders_seen)}/8")
        assert len(orders_seen) >= 2, f"expected diverse orders across seeds, got {orders_seen}"

        if not is_linux:
            fk_err = cli.send({"cmd": "fork_serve", "socket_path": "/tmp/x.sock", "seeds": [1]})
            assert fk_err.get("type") == "error" and "Linux-only" in str(fk_err.get("message")), f"unexpected non-Linux response: {fk_err}"
            print("[selftest] non-Linux fork_serve guard: PASS (run --selftest on Linux VM to test OS fork(2))")
            return 0

        # 5. Linux OS fork(2) end-to-end test (separate one-time fork_init JIT warm-up!)
        t_init0 = time.perf_counter()
        init_res = cli.send({"cmd": "fork_init"})
        fork_init_ms = (time.perf_counter() - t_init0) * 1000.0
        assert init_res.get("type") == "fork_init_result" and init_res.get("ok"), f"fork_init failed: {init_res}"
        print(f"[selftest] fork_init_ms={fork_init_ms:.2f}")

        seeds = [1000 + i for i in range(n_forks)]
        outs, timing = cli.run_fork_rollouts(seeds, _default_simple_policy)
        summ = summarize_rollouts(outs)
        print(f"[selftest] fork_serve summary: {summ}")
        print(f"[selftest] fork_serve timing: {timing}")
        assert summ["errors"] == 0, f"fork rollouts had errors: {[o for o in outs if o.outcome in ('error', 'truncated')]}"
        assert summ["aborted"] == 0, f"fork rollouts aborted prematurely: {[o for o in outs if o.outcome == 'aborted'][:3]}"
        assert summ["wins"] + summ["wiped"] == n_forks, f"incomplete fights: {summ}"
        assert timing["fork_meta"]["abnormal_exits"] == 0, f"abnormal exits: {timing['fork_meta']}"

        # Repeat with same seeds after shuffling parent's draw pile -> identical outcomes!
        dp_ids = [c["id"].replace("CARD.", "") for c in (r_pin["state"].get("draw_pile") or [])]
        cli.send({"cmd": "set_draw_order", "cards": list(reversed(dp_ids))})
        outs2, timing2 = cli.run_fork_rollouts(seeds, _default_simple_policy, tag=2)
        print(f"[selftest] fork_serve repeat timing: {timing2}")
        for o1, o2 in zip(outs, outs2):
            assert o1.resample.get("draw_order_ids") == o2.resample.get("draw_order_ids"), (
                f"fork permutation leak for seed {o1.seed}: {o1.resample} vs {o2.resample}"
            )
            assert o1.outcome == o2.outcome and o1.hp_end == o2.hp_end and o1.rounds == o2.rounds, (
                f"fork determinism mismatch for seed {o1.seed}: {o1} vs {o2}"
            )
        print("[selftest] Linux fork(2) canonical invariance & determinism: PASS")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Sts2Headless OS-fork rollout client & selftest")
    ap.add_argument("--selftest", action="store_true", help="Run cross-platform resampler (and Linux fork) selftest")
    ap.add_argument("--n-forks", type=int, default=8, help="Number of forked worlds for Linux selftest")
    ap.add_argument("--dotnet-bin", default="dotnet", help="Path to dotnet runtime binary")
    args = ap.parse_args()
    if args.selftest:
        return run_selftest(n_forks=args.n_forks, dotnet_bin=args.dotnet_bin)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
