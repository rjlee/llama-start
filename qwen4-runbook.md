# Qwen4-35B-A3B on llm.home — bring-up runbook

Preparation state as of 2026-12-08. Image is pulled and validated; the weights
download is the only thing left to finish.

## Artifacts

| Item | Path / value |
|---|---|
| Weights | `/rpool/data/models/qwen4-35b-a3b-autoround-int4-fp8ple` on **pve.home** (mounted as `/models` in LXC 108) |
| Weights repo | `wasifb/Qwen4-35B-A3B-AutoRound-W4A16` @ `94890df033ac16534955285550e784ce76967b57` (42.40 GB) |
| Image | `vllm/vllm-openai@sha256:63a160daa7b2c7eac713d2097c6d84d52d4ccf9a935788acdd610a563d39d286` |
| Compose | `/root/docker/llama-server/compose/vllm-qwen4-35b-a3b-single-fast.yml` |
| Overlays | `/root/docker/club-3090/models/qwen4-35b-a3b/vllm-qwen4/patches/` |
| Reference | club-3090 `v0.13.0-118-gb01e006d`, slug `vllm/qwen4-35b-a3b-single-fast` |

## Pre-flight (already done)

- club-3090 fast-forwarded: `v0.13.0-118-gb01e006d`, 0 ahead, only the known
  untracked `models/qwen3.6-27b/.../mtp-adapted.yml` remains.
- Disk reclaimed on llm.home: 46 GB → 79 GB free (removed sglang-exl3,
  ik-llama-cu13-server, one stale prism image; digests recorded).
- `llama-start` taught to read vLLM composes (`MAX_MODEL_LEN` for CTX,
  `--speculative-config` method mtp for the MTP column). Backup at
  `llama-start.bak.pre-vllm`. Listing now shows `vllm-qwen4-… 195k … MTP Y`.
- Compose validated with `docker compose config` (exit 0).

## Tokenizer (important)

The checkpoint's root `tokenizer_config.json` maps `AutoTokenizer` to
`tokenization_qwen4.Qwen4Tokenizer`, which ships as a `.py` beside the weights.
vLLM's `CachedHfTokenizer` defaults `trust_remote_code=False`, so the compose
passes **`--trust-remote-code`** (the image already has `tiktoken`; the renderer
needs the native chat encoder, so `tokenizer-compat/` is *not* a substitute).
Fetched into the weights dir: `tokenization_qwen4.py`, `encoding_qwen4.py`,
`processing_qwen4.py`, `qwen4_detector.py`, plus `tiktoken.model` and the
`tokenizer-compat/` set.

Verified offline (`TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1`): tokenizer class
`CachedQwen4Tokenizer` (vocab 248,320), `Qwen4Tokenizer.apply_chat_template`
renders 28 ids for a one-line prompt, `get_config()` → `Qwen4ExpConfig`
(`Qwen4MoeForConditionalGeneration`). Note the official club-3090 profile's
`files:` list is **wrong** — it omits these four `.py` files and
`tokenizer-compat/{vocab.json,merges.txt}`; a clean `--include` pull would
produce an unloadable tokenizer.

## Bring-up

```bash
cd /root/docker/llama-server
./llama-start vllm-qwen4-35b-a3b-single-fast
```

Cold boot compiles kernels (~224 s on club-3090's cold cache; the cache volume
makes later boots faster). `llama-start` now derives its health wait from the
compose's `start_period` + 120 s (floor 300 s), i.e. 1,020 s here, and aborts
early with the last 40 log lines if the container exits.

Sanity:
```bash
curl -s localhost:8080/v1/models
curl -s localhost:8080/v1/chat/completions -H 'content-type: application/json' \
  -d '{"model":"qwen4-35b-a3b","messages":[{"role":"user","content":"Say OK"}],"max_tokens":20}'
nvidia-smi --query-gpu=memory.used --format=csv,noheader
free -g          # host RAM: experts/engram live here
```

## Benchmark

```bash
cd /root/docker/club-3090
URL=http://localhost:8080 CONTAINER=llama-server \
  bash scripts/bench.sh 2>&1 | tee /root/docker/llama-server/benchmark/qwen4-20261207.log
```

Comparable prior runs on the same harness: `bonsai25-20261201.log`,
`inkling2mini-20261201.log`.

Then functional:
```bash
URL=http://localhost:8080 CONTAINER=llama-server bash scripts/verify-full.sh
```

## Measured numbers (2026-12-08, this box)

Final config: **stock 350 W**, PLE table in pve's ARC. Canonical bench:

narr **201.47 wall / 207.17 decode**, code **247.83 / 258.34**, prefill
**10,053 @10K / 9,470 @90K**, decode @10K/90K depth **208.5 / 175.7**,
TTFT 135/131 ms, MTP acceptance **2.434**, peak 23,378 MiB (1,198 MB free),
280 W / 49°C mid-run.

That is 98–102% of the club-3090 390 W reference (narr 210.82 / code 258.25,
prefill 9,898 / 9,308) at 40 W less. Journey: HDD table → ~10 tok/s; SSD pool
→ 173/233; SSD + ARC (26 GB) → 207/258. A 390 W run did not move decode
(+1.4% narrative, 0 code), so the cap stays 350.

Quality `--medium` (thinking ON, effort high, server sampler, 75 tasks,
2m48s): **70/75 (93.3%)** — toolcall 14/15, instructfollow 14/15,
structoutput 14/15, dataextract 13/15, reasonmath **15/15**. All five misses
are deterministic-format (wrong first tool, not-uppercase, text/binary
boundary, array-vs-object shape, two cosmetic extraction strings); zero
timeouts/refusals. Full gate (sandboxed BugFind/HermesAgent/CLI packs + soak)
still open.

## Known risks

1. **VRAM margin.** 1,198 MB free measured at 200,192 ctx (above the 1,024 MB
   floor). If boot ever fails on VRAM, lower `GPU_MEMORY_UTILIZATION` and
   `MAX_MODEL_LEN` together.
2. **Host RAM.** LXC 108 = 32 GB, no swap. The engram table is disk-offloaded
   from the **SSD pool** (`ssdpool/qwen4-ple`, per-file mounts in the compose).
   Do **not** switch to `--engram-config.cpu_offload`: pinning the 20.5 GB
   table in host RAM OOM'd and hung pve.home on 2026-12-08.
3. **PLE storage / ARC.** The 11 FP8-PLE shards must exist at `/ssd-models`
   in LXC 108 (mp2 → `ssdpool/qwen4-ple`, recordsize 16K) or the compose won't
   start. Serving from the HDD mirror capped decode at ~10 tok/s. pve's
   `zfs_arc_max` is now **26 GB** (modprobe, persistent); the table needs to be
   resident in ARC to hit 207/258 — preload with
   `cat /ssdpool/qwen4-ple/*.safetensors | dd of=/dev/null bs=1M` on pve after
   `sync; echo 3 > /proc/sys/vm/drop_caches` (ARC won't grow past ~8 GB while
   free RAM is under ~2 GB). If decode degrades to ~175, re-preload.
4. **Memlock.** Hard limit is 8192 KB and cannot be raised in-container;
   `memlock: -1` is deliberately absent. `ulimits.stack` (64 MB) and
   `nofile` (65536/65536) are set in the compose.
5. **Temp compose.** If Qwen4 is rejected, restore Inkling:
   `./llama-start inkling-2-mini-strata-maya` (it was the live default,
   started 2026-12-04).
6. **Template trap.** Never pass a server-side `--reasoning-effort`: Qwen4's
   renderer 500s on a contradictory pair with `ENABLE_THINKING=false`.

7. **Thinking presence/budget (ported from club-3090, 2026-12-11).** The thinking
   sampler's presence is 1.5 (not the card's 0.0) and a thinking budget by effort
   (low 8192 / medium 16384 / high 16384 / xhigh 32768) is applied by two boot-time
   vLLM patches mounted from the club-3090 clone (`models/qwen3.8-27b/vllm/patches/`).
   Both fix Qwen4's agent-session narration loop. ⚠️ On this image only the floor
   applies (16,384; 32,768 at `xhigh`): the Rust frontend builds requests without
   patch B's Python chat path. `THINKING_BUDGETS=off` disables the budget;
   `PRESENCE_PENALTY=0.0` restores the card row. Boot logs carry
   `[effort-budget] v1 … floor=16384`, `[vllm-effort-budget] applied`,
   `[vllm-default-thinking-budget] applied`.
