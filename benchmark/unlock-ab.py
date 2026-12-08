#!/usr/bin/env python3
"""gpu-unlock A/B harness for llm.home.

Measures what gpu-unlock is supposed to change (FP16/BF16 tensor throughput ->
llama.cpp prompt processing) and what it should not change (decode).

Protocol per point: cache_prompt=false so every request evaluates the whole
prompt, n_predict=1 with temperature 0 so the measurement is prompt eval only.
Decode is measured separately with a fixed 512-token prompt and 256 predicted
tokens (includes the MTP speculative-decode path).

Each request also records a sha256 of the generated text at temperature 0 so
the pre/post runs can be compared for bit-identical output.

Usage: unlock-ab.py [--label baseline] [--out results/unlock-<label>.json]
"""

import argparse
import hashlib
import json
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ENDPOINT = "http://localhost:8080"
SEED = (
    "In a distributed system, the scheduler must decide which worker receives "
    "the next task while keeping latency low and utilisation high. "
)

PREFILL_POINTS = [(2048, 3), (8192, 3), (32768, 2)]
DECODE_REPS = 3
DECODE_PROMPT_TOKENS = 512
DECODE_N_PREDICT = 256


def get(path, timeout=60):
    req = urllib.request.Request(ENDPOINT + path)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def post(path, payload, timeout=3600):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(ENDPOINT + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def token_count(text):
    return len(post("/tokenize", {"content": text})["tokens"])


def build_prompt(target):
    """Longest prefix of the repeated seed whose token count is <= target."""
    base = SEED * max(1, target // 20 + 2)
    lo, hi = 0, len(base)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = base[:mid]
        if token_count(candidate) <= target:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


class GpuSampler(threading.Thread):
    """Sample power/clock/temp while a request runs."""

    def __init__(self, interval=0.5):
        super().__init__(daemon=True)
        self.interval = interval
        self.samples = []
        self._stop = threading.Event()

    def run(self):
        while not self._stop.is_set():
            try:
                out = subprocess.run(
                    ["nvidia-smi",
                     "--query-gpu=power.draw,temperature.gpu,clocks.sm,"
                     "clocks.mem,utilization.gpu,utilization.memory,pstate",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=10).stdout.strip()
                if out:
                    self.samples.append(out)
            except (OSError, subprocess.SubprocessError):
                pass
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()
        self.join(timeout=5)
        return self.samples


def summarise(samples):
    if not samples:
        return {}
    import statistics as st

    def col(i, cast=float):
        vals = []
        for line in samples:
            parts = [p.strip() for p in line.split(",")]
            try:
                vals.append(cast(parts[i]))
            except (IndexError, ValueError):
                pass
        return vals

    power = col(0)
    temp = col(1, float)
    sm = [v for v in col(2) if v == v and v > 0]
    mem = [v for v in col(3) if v == v and v > 0]
    util = col(4)
    return {
        "samples": len(samples),
        "power_avg_w": round(st.mean(power), 1) if power else None,
        "power_peak_w": round(max(power), 1) if power else None,
        "temp_max_c": round(max(temp), 1) if temp else None,
        "sm_clock_avg_mhz": round(st.mean(sm)) if sm else None,
        "sm_clock_max_mhz": max(sm) if sm else None,
        "mem_clock_avg_mhz": round(st.mean(mem)) if mem else None,
        "util_avg_pct": round(st.mean(util), 1) if util else None,
    }


def gpu_snapshot():
    fields = ("name,driver_version,vbios_version,pstate,clocks.sm,"
              "clocks.max.sm,clocks.mem,power.draw,power.limit,"
              "temperature.gpu,utilization.gpu,memory.used,memory.total")
    out = subprocess.run(["nvidia-smi", f"--query-gpu={fields}",
                          "--format=csv,noheader"],
                         capture_output=True, text=True, timeout=20).stdout.strip()
    return dict(zip(fields.split(","), [p.strip() for p in out.split(",")]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="baseline")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    here = Path(__file__).resolve().parent
    out_path = Path(args.out) if args.out else here / "results" / f"unlock-{args.label}.json"

    report = {
        "label": args.label,
        "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "endpoint": ENDPOINT,
        "gpu_before": gpu_snapshot(),
        "props": {k: v for k, v in get("/props").items()
                  if k in ("model_path", "total_slots", "n_ctx", "build_info")},
        "prefill": [],
        "decode": [],
    }

    print(f"# gpu-unlock A/B — label={args.label}")
    print(f"# gpu: {report['gpu_before'].get('name')} driver "
          f"{report['gpu_before'].get('driver_version')} vbios "
          f"{report['gpu_before'].get('vbios_version')}")

    # Warm up so the first timed point is not a cold-start.
    print("# warmup ...", flush=True)
    post("/completion", {"prompt": SEED, "n_predict": 32, "cache_prompt": False,
                         "temperature": 0})

    for target, reps in PREFILL_POINTS:
        prompt = build_prompt(target)
        rates = []
        for rep in range(reps):
            sampler = GpuSampler()
            sampler.start()
            t0 = time.monotonic()
            result = post("/completion", {
                "prompt": prompt, "n_predict": 1, "cache_prompt": False,
                "temperature": 0,
            })
            wall = time.monotonic() - t0
            samples = sampler.stop()
            t = result["timings"]
            point = {
                "target_tokens": target,
                "rep": rep + 1,
                "prompt_n": t["prompt_n"],
                "prompt_ms": t["prompt_ms"],
                "prompt_per_second": round(t["prompt_per_second"], 2),
                "wall_s": round(wall, 2),
                "gpu": summarise(samples),
            }
            report["prefill"].append(point)
            rates.append(t["prompt_per_second"])
            print(f"  prefill target={target:6d} rep={rep + 1} "
                  f"n={t['prompt_n']:6d} {t['prompt_per_second']:8.2f} tok/s "
                  f"({wall:.1f}s) power={point['gpu'].get('power_avg_w')}W "
                  f"sm={point['gpu'].get('sm_clock_avg_mhz')}MHz", flush=True)
        report["prefill"].append({
            "target_tokens": target,
            "summary": True,
            "mean_prompt_per_second": round(sum(rates) / len(rates), 2),
            "reps": len(rates),
        })

    prompt = build_prompt(DECODE_PROMPT_TOKENS)
    hashes = []
    for rep in range(DECODE_REPS):
        sampler = GpuSampler()
        sampler.start()
        result = post("/completion", {
            "prompt": prompt, "n_predict": DECODE_N_PREDICT,
            "cache_prompt": False, "temperature": 0, "seed": 0,
        })
        samples = sampler.stop()
        t = result["timings"]
        content = result.get("content") or ""
        digest = hashlib.sha256(content.encode()).hexdigest()
        hashes.append(digest)
        point = {
            "rep": rep + 1,
            "prompt_n": t["prompt_n"],
            "predicted_n": t["predicted_n"],
            "prompt_per_second": round(t["prompt_per_second"], 2),
            "predicted_per_second": round(t["predicted_per_second"], 2),
            "draft_n": t.get("draft_n"),
            "draft_n_accepted": t.get("draft_n_accepted"),
            "content_sha256": digest,
            "gpu": summarise(samples),
        }
        report["decode"].append(point)
        print(f"  decode rep={rep + 1} pp={t['prompt_per_second']:7.2f} "
              f"tg={t['predicted_per_second']:7.2f} tok/s "
              f"mtp={t.get('draft_n_accepted')}/{t.get('draft_n')} "
              f"sha={digest[:12]}", flush=True)

    tg = [p["predicted_per_second"] for p in report["decode"]]
    report["decode_summary"] = {
        "mean_predicted_per_second": round(sum(tg) / len(tg), 2),
        "content_sha256_stable": len(set(hashes)) == 1,
        "content_sha256": hashes[0] if hashes else None,
        "reps": len(tg),
    }
    report["gpu_after"] = gpu_snapshot()
    report["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n")

    print()
    print(f"# prefill summary ({args.label})")
    for p in report["prefill"]:
        if p.get("summary"):
            print(f"  {p['target_tokens']:6d} tok: "
                  f"{p['mean_prompt_per_second']:8.2f} tok/s (n={p['reps']})")
    print(f"# decode mean: {report['decode_summary']['mean_predicted_per_second']} tok/s "
          f"(deterministic={report['decode_summary']['content_sha256_stable']})")
    print(f"# wrote {out_path}")


if __name__ == "__main__":
    main()
