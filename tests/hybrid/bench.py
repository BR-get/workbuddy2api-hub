# -*- coding: utf-8 -*-
"""High-concurrency A/B benchmark harness (asyncio driver + process-tree telemetry).

Measures throughput, TTFT (excluding headers/heartbeats/empty deltas), total
latency P50/P95/P99, error rate, peak/median full process-tree RSS, CPU seconds
per 1k requests, and SQLite WAL size across baseline / python / passthrough / go.

Run with: python tests/hybrid/bench.py --help
"""
import argparse
import asyncio
import csv
import json
import math
import os
import random
import statistics
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from _harness import (  # noqa: E402
    GatewayProcess,
    build_synthetic_env,
    gateway_binary_path,
    sample_process_tree,
)
from mock_upstream import MockUpstreamServer  # noqa: E402


def _percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(sorted_vals[int(k)])
    return float(sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f))


def _chunk_has_meaningful_content(data_line: str) -> bool:
    if not data_line or data_line == "[DONE]" or data_line.startswith(":"):
        return False
    try:
        obj = json.loads(data_line)
    except Exception:
        return False
    if not isinstance(obj, dict):
        return False
    for ch in obj.get("choices") or []:
        if not isinstance(ch, dict):
            continue
        delta = ch.get("delta") or {}
        if delta.get("content") or delta.get("reasoning_content") or delta.get("tool_calls"):
            return True
    return False


async def _one_request(
    host: str,
    port: int,
    path: str,
    body_bytes: bytes,
    api_key: Optional[str],
    stream: bool,
    timeout: float = 30.0,
) -> Tuple[bool, int, Optional[float], float]:
    t0 = time.monotonic()
    ttft_ms: Optional[float] = None
    status = 0
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    except Exception:
        return False, 0, None, (time.monotonic() - t0) * 1000.0
    try:
        hdrs = [
            f"POST {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Content-Type: application/json",
            f"Content-Length: {len(body_bytes)}",
            "Connection: close",
        ]
        if api_key:
            hdrs.append(f"Authorization: Bearer {api_key}")
        writer.write(("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii") + body_bytes)
        await writer.drain()

        status_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not status_line:
            return False, 0, None, (time.monotonic() - t0) * 1000.0
        parts = status_line.decode("latin1").split(" ")
        if len(parts) >= 2 and parts[1].isdigit():
            status = int(parts[1])
        is_chunked = False
        while True:
            hline = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not hline or hline in (b"\r\n", b"\n"):
                break
            low = hline.decode("latin1").lower()
            if low.startswith("transfer-encoding:") and "chunked" in low:
                is_chunked = True

        if status != 200:
            await asyncio.wait_for(reader.read(4096), timeout=timeout)
            return False, status, None, (time.monotonic() - t0) * 1000.0

        if stream:
            buf = b""
            while True:
                if is_chunked:
                    sz_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
                    if not sz_line:
                        break
                    sz = int(sz_line.strip().split(b";", 1)[0], 16)
                    if sz == 0:
                        await reader.readline()
                        break
                    chunk = await asyncio.wait_for(reader.readexactly(sz), timeout=timeout)
                    await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
                else:
                    chunk = await asyncio.wait_for(reader.read(8192), timeout=timeout)
                    if not chunk:
                        break
                buf += chunk
                while b"\n" in buf:
                    line_b, buf = buf.split(b"\n", 1)
                    line_s = line_b.decode("utf-8", "replace").rstrip("\r")
                    if line_s.startswith("data:"):
                        payload = line_s[5:].lstrip()
                        if ttft_ms is None and _chunk_has_meaningful_content(payload):
                            ttft_ms = (time.monotonic() - t0) * 1000.0
        else:
            raw = await asyncio.wait_for(reader.read(), timeout=timeout)
            if raw:
                ttft_ms = (time.monotonic() - t0) * 1000.0
        return True, status, ttft_ms, (time.monotonic() - t0) * 1000.0
    except Exception:
        return False, status, ttft_ms, (time.monotonic() - t0) * 1000.0
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _drive_load(
    host: str,
    port: int,
    concurrency: int,
    duration_s: float,
    profile: str,
    api_key: Optional[str],
    seed: int,
) -> Dict[str, Any]:
    pad_short = "A" * 900
    body_short = json.dumps({
        "model": "deepseek-v4.1-flash",
        "stream": False,
        "messages": [{"role": "user", "content": f"[mock:short:delay_ms=20,bytes=4096] {pad_short}"}],
    }).encode("utf-8")
    body_sse = json.dumps({
        "model": "deepseek-v4.1-flash",
        "stream": True,
        "messages": [{"role": "user", "content": "[mock:sse:ttft_ms=25,interval_ms=5,frames=20,bytes=256] go"}],
    }).encode("utf-8")
    body_long = json.dumps({
        "model": "deepseek-v4.1-flash",
        "stream": True,
        "messages": [{"role": "user", "content": "[mock:long:duration_ms=1500,heartbeat_ms=200] long"}],
    }).encode("utf-8")

    rng = random.Random(seed + concurrency)
    end_at = time.monotonic() + duration_s
    ok_count = 0
    err_count = 0
    ttfts: List[float] = []
    totals: List[float] = []

    async def worker(wid: int):
        nonlocal ok_count, err_count
        local_rng = random.Random(seed + wid * 131 + concurrency)
        while time.monotonic() < end_at:
            if profile == "short":
                path, payload, is_stream = "/v1/chat/completions", body_short, False
            elif profile == "sse":
                path, payload, is_stream = "/v1/chat/completions", body_sse, True
            elif profile == "long":
                path, payload, is_stream = "/v1/chat/completions", body_long, True
            else:
                r = local_rng.random()
                if r < 0.7:
                    path, payload, is_stream = "/v1/chat/completions", body_sse, True
                else:
                    path, payload, is_stream = "/v1/chat/completions", body_short, False
            ok, _st, ttft, tot = await _one_request(host, port, path, payload, api_key, is_stream)
            if time.monotonic() <= end_at + 1.0:
                if ok:
                    ok_count += 1
                    if ttft is not None:
                        ttfts.append(ttft)
                    totals.append(tot)
                else:
                    err_count += 1

    await asyncio.gather(*(worker(i) for i in range(concurrency)))
    ttfts.sort()
    totals.sort()
    total_reqs = ok_count + err_count
    return {
        "ok": ok_count,
        "errors": err_count,
        "error_rate": (err_count / total_reqs) if total_reqs else 0.0,
        "rps": ok_count / max(0.001, duration_s),
        "ttft_p50_ms": round(_percentile(ttfts, 50), 2),
        "ttft_p95_ms": round(_percentile(ttfts, 95), 2),
        "ttft_p99_ms": round(_percentile(ttfts, 99), 2),
        "total_p50_ms": round(_percentile(totals, 50), 2),
        "total_p95_ms": round(_percentile(totals, 95), 2),
    }


def _run_one_cell(
    engine: str,
    concurrency: int,
    warmup_s: float,
    measure_s: float,
    profile: str,
    seed: int,
    baseline_dir: Optional[str] = None,
) -> Dict[str, Any]:
    if engine in ("passthrough", "go") and not os.path.isfile(gateway_binary_path()):
        return {"engine": engine, "concurrency": concurrency, "status": "blocked", "error": "missing wb-gateway binary"}
    repo_dir = baseline_dir if engine == "baseline" else ROOT
    gw_engine = "python" if engine in ("baseline", "python") else "go"
    native_routes = ["chat", "responses", "messages"] if engine == "go" else []
    extra_args: List[str] = []
    if engine in ("passthrough", "go"):
        extra_args.extend(["--gateway-engine", gw_engine])
        if native_routes:
            extra_args.extend(["--gateway-native-routes", ",".join(native_routes)])

    with MockUpstreamServer(seed=seed) as upstream:
        with tempfile.TemporaryDirectory(prefix=f"wb-bench-{engine}-") as tmp:
            acc_dir, usage_dir, env = build_synthetic_env(
                tmp,
                upstream.base_url,
                gateway_engine=gw_engine,
                native_routes=native_routes,
                enable_messages=True,
            )
            env["WB_MAX_CONCURRENT_CHAT"] = str(max(256, concurrency + 64))
            with GatewayProcess(acc_dir, usage_dir, env, extra_args=extra_args, repo_dir=repo_dir) as gw:
                if warmup_s > 0:
                    asyncio.run(_drive_load(gw.host, gw.port, min(concurrency, 32), warmup_s, profile, "wb-test-key-01", seed))
                snap0 = sample_process_tree(gw.proc.pid)
                rss_samples: List[int] = [snap0["rss_bytes"]]
                stop_sampler = threading.Event()

                def _sampler():
                    while not stop_sampler.is_set():
                        s = sample_process_tree(gw.proc.pid)
                        rss_samples.append(s["rss_bytes"])
                        stop_sampler.wait(0.25)

                t = threading.Thread(target=_sampler, daemon=True)
                t.start()
                t0 = time.monotonic()
                try:
                    metrics = asyncio.run(_drive_load(gw.host, gw.port, concurrency, measure_s, profile, "wb-test-key-01", seed))
                finally:
                    wall_s = time.monotonic() - t0
                    stop_sampler.set()
                    t.join(timeout=2.0)
                snap1 = sample_process_tree(gw.proc.pid)
                cpu_delta = max(0.0, snap1["cpu_seconds"] - snap0["cpu_seconds"])
                wal_path = os.path.join(usage_dir, "ledger.sqlite3-wal")
                wal_bytes = os.path.getsize(wal_path) if os.path.isfile(wal_path) else 0
                peak_rss_mb = max(rss_samples) / (1024 * 1024) if rss_samples else 0.0
                med_rss_mb = statistics.median(rss_samples) / (1024 * 1024) if rss_samples else 0.0
                cpu_per_1k = (cpu_delta / metrics["ok"] * 1000.0) if metrics["ok"] > 0 else 0.0
                return {
                    "engine": engine,
                    "profile": profile,
                    "concurrency": concurrency,
                    "wall_s": round(wall_s, 3),
                    "ok": metrics["ok"],
                    "errors": metrics["errors"],
                    "error_rate": round(metrics["error_rate"], 5),
                    "rps": round(metrics["rps"], 2),
                    "ttft_p50_ms": metrics["ttft_p50_ms"],
                    "ttft_p95_ms": metrics["ttft_p95_ms"],
                    "ttft_p99_ms": metrics["ttft_p99_ms"],
                    "total_p50_ms": metrics["total_p50_ms"],
                    "total_p95_ms": metrics["total_p95_ms"],
                    "peak_rss_mb": round(peak_rss_mb, 2),
                    "median_rss_mb": round(med_rss_mb, 2),
                    "cpu_seconds": round(cpu_delta, 3),
                    "cpu_per_1k_req_s": round(cpu_per_1k, 4),
                    "wal_bytes": wal_bytes,
                    "procs": snap1["proc_count"],
                }


def _verify_direct_mock(concurrency: int, profile: str, seed: int) -> Dict[str, Any]:
    """Prove the load driver + mock upstream do not saturate directly."""
    with MockUpstreamServer(seed=seed) as upstream:
        res = asyncio.run(_drive_load("127.0.0.1", upstream.port, min(concurrency, 100), 2.0, profile, None, seed))
        return {"direct_mock_rps": round(res["rps"], 2), "direct_error_rate": round(res["error_rate"], 5)}


def main():
    ap = argparse.ArgumentParser(description="Benchmark hybrid gateway engines")
    ap.add_argument("--engines", default="python", help="Comma-separated: baseline,python,passthrough,go")
    ap.add_argument("--concurrency", default="10,50,100", help="Comma-separated concurrency levels")
    ap.add_argument("--warmup", type=float, default=5.0)
    ap.add_argument("--seconds", type=float, default=15.0)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--seed", type=int, default=260)
    ap.add_argument("--profile", default="sse", choices=("short", "sse", "long", "mixed"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--baseline-dir", default=None)
    args = ap.parse_args()

    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    levels = [int(x.strip()) for x in args.concurrency.split(",") if x.strip()]
    os.makedirs(args.out, exist_ok=True)

    direct_check = _verify_direct_mock(max(levels), args.profile, args.seed)
    raw_rows: List[Dict[str, Any]] = []

    for r_idx in range(args.repeat):
        # Interleave engine order across rounds to cancel thermal/cache drift
        order = list(engines)
        if r_idx % 2 == 1:
            order.reverse()
        for conc in levels:
            for eng in order:
                row = _run_one_cell(
                    eng, conc, args.warmup, args.seconds, args.profile, args.seed + r_idx, args.baseline_dir
                )
                row["round"] = r_idx + 1
                raw_rows.append(row)

    # Aggregate 3-round medians per (engine, concurrency)
    summary_rows: List[Dict[str, Any]] = []
    for conc in levels:
        for eng in engines:
            cell = [r for r in raw_rows if r.get("engine") == eng and r.get("concurrency") == conc and "rps" in r]
            if not cell:
                continue
            summary_rows.append({
                "engine": eng,
                "concurrency": conc,
                "profile": args.profile,
                "rounds": len(cell),
                "median_rps": round(statistics.median(r["rps"] for r in cell), 2),
                "median_ttft_p95_ms": round(statistics.median(r["ttft_p95_ms"] for r in cell), 2),
                "median_total_p95_ms": round(statistics.median(r["total_p95_ms"] for r in cell), 2),
                "median_peak_rss_mb": round(statistics.median(r["peak_rss_mb"] for r in cell), 2),
                "median_cpu_per_1k_s": round(statistics.median(r["cpu_per_1k_req_s"] for r in cell), 4),
                "max_error_rate": round(max(r["error_rate"] for r in cell), 5),
            })

    with open(os.path.join(args.out, "raw_runs.json"), "w", encoding="utf-8") as fh:
        json.dump({"direct_check": direct_check, "rows": raw_rows}, fh, ensure_ascii=False, indent=2)
    with open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump({"direct_check": direct_check, "summary": summary_rows}, fh, ensure_ascii=False, indent=2)
    if raw_rows:
        fieldnames = sorted({k for r in raw_rows for k in r.keys()})
        with open(os.path.join(args.out, "raw_runs.csv"), "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fieldnames)
            w.writeheader()
            w.writerows(raw_rows)
    if summary_rows:
        s_fields = list(summary_rows[0].keys())
        with open(os.path.join(args.out, "summary.csv"), "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=s_fields)
            w.writeheader()
            w.writerows(summary_rows)

    print(json.dumps({"direct_check": direct_check, "summary": summary_rows}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
