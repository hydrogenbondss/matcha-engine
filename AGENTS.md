# Matcha Engine — Agent Guide

Matcha Engine is a single Python CLI (`matcha`) that turns a YAML character
config into a consistent sprite set (via ComfyUI + Stable Diffusion) and
deploys the results into a Ren'Py project. See `README.md` for usage and
`STRATEGY.md` for positioning. Progress lives in `TIMELINE.md`.

## Repo layout

- `main` is the real, current branch — the application code lives here
  (HEAD 2026-11-15 at last check). Do **not** check out old feature
  branches: the earlier note claiming `main` was a stub and code lived
  on `cursor/setup-dev-environment-c8f9` (PR #2) was wrong and that
  branch is dead.
- P0 fixes (2026-12-10, local only, unmerged): VNCCS marked
  experimental, deploy-path bugs fixed, ComfyUI timeouts/progress,
  friendly YAML errors. See `~/workspace/matcha-audit/p0-fixes-2026-12-10.md`.

## Local / Cloud environment

- Python 3.12 recommended (project requires `>=3.10`). Create a venv at
  `.venv` (gitignored):

  ```bash
  python3.12 -m venv .venv
  .venv/bin/pip install -e . pytest
  ```

- Activate (`. .venv/bin/activate`) or call binaries directly
  (`.venv/bin/python`, `.venv/bin/matcha`, `.venv/bin/pytest`).

### Test / run

- Tests: `.venv/bin/python -m pytest tests/` — fully mocked, no ComfyUI or
  GPU needed. This is the primary correctness signal (151 tests as of
  2026-12-10, after the P0 fixes).
- Run the CLI: `matcha init <name>` scaffolds a project; `matcha character
  <config.yaml> [--dry-run] [--deploy --project <renpy-dir>]` runs the
  pipeline. Opt-in Ren'Py scaffolding: `--layered`, `--side-image`.
- No linter/formatter is configured (no ruff/flake8/black config).

### ComfyUI dependency (non-obvious)

- `matcha character` (without `--dry-run`) requires a running ComfyUI server
  at `127.0.0.1:8188` speaking HTTP **and** WebSocket, with the
  checkpoint/LoRA named in the YAML installed server-side.
- Cloud VMs typically have neither ComfyUI nor a GPU — real generation cannot
  run there. Local Macs may have ComfyUI installed but idle; start the server
  before a real run.
- To exercise the pipeline end-to-end without a GPU, stand up a mock ComfyUI
  server implementing `GET /object_info/{node}`, `POST /prompt`,
  `GET /history/{pid}`, `GET /view`, and a `GET /ws` WebSocket that emits an
  `executing` frame with `node: null` to signal completion. `--dry-run` only
  hits `/object_info` (preflight), so a plain HTTP mock is enough for that
  path.

### Confirmed local models (Mac, 2026-07-22)

Inspected without generating:

| Asset | Path | Notes |
|---|---|---|
| LoRA `small_hours_style_v1` | `~/ComfyUI/models/loras/` | **SD1.5** — trained on `sd-v1-5-pruned`; **black/NaN on Mac MPS** with anythingV5 |
| LoRA `last` (interim) | `~/ComfyUI/models/loras/` (from `~/SmallHours_LoRA_test`) | Works @ ~0.7 with anythingV5 on Mac MPS |
| Checkpoint `anythingV5PrtRE` | `~/ComfyUI/models/checkpoints/` | SD1.5 anime checkpoint |
| Checkpoint `sd_xl_base` | `~/ComfyUI/models/checkpoints/` | SDXL — do **not** pair with these LoRAs |

Trigger word observed in training tags: `sh_style`.
Checked-in example Ren'Py project for strangers: `examples/sample-vn/`
(Placeholder art until `matcha character --deploy`). Local dogfood target:
`sandbox-renpy/` (gitignored throwaway). Do **not** deploy into
your live game project while it is being polished — Ren'Py auto-loads every
`game/*.rpy` and matcha would inject characters into the real game.
Optional later: hand-copy assets or deploy under a non-conflicting name
when the user asks.

Start ComfyUI (local Mac MPS — required flags):

```bash
export PYTORCH_MPS_HIGH_WATERMARK_RATIO=0.0
cd ~/ComfyUI && ./venv/bin/python main.py \
  --listen 127.0.0.1 --port 8188 \
  --fp32-vae --cpu-vae --lowvram --use-split-cross-attention
```

Do **not** pass `--force-fp16` on this machine — it produces NaN → solid black
PNGs. Prefer `512×512` over `512×768` to avoid MPS OOM; raise
`PYTORCH_MPS_HIGH_WATERMARK_RATIO` as above.

**LoRA caveat (2026-07-23):** `small_hours_style_v1.safetensors` currently
yields black images on Mac MPS with `anythingV5PrtRE` (even at strength 0.5).
Working interim: `last.safetensors` (from `~/SmallHours_LoRA_test`) at ~0.7.
Base checkpoint alone also works.

**LoRA clip strength (2026-07-27):** On Mac MPS, setting both
`strength_model` and `strength_clip` on `LoraLoader` produces half-static /
corrupted PNGs. Matcha forces `strength_clip=0.0` and only applies
`lora_strength` to the model. Base checkpoint with `--lora none` stays clean.

**IP-Adapter (2026-07-27):** Code path exists (`ip_adapter_weight` > 0) and
CLIP-ViT-H + `ip-adapter_sd15` are installed under `~/ComfyUI/models/`. On
this Mac MPS stack, IP-Adapter currently yields noise/corruption (even with
`--lora none` / light adapter). Leave `ip_adapter_weight: 0` locally; try on
CUDA when available. Consistency on MPS stays prompt+seed for now.

**After heavy IP-Adapter runs:** ComfyUI/MPS can stay wedged so even plain
txt2img (no LoRA) produces half-static frames. Fully quit ComfyUI (or reboot)
before the next clean run; do not rely on a soft restart alone.

Not useful for matcha: unrelated local tooling on the author's machine.
`~/kohya_ss` is only needed if retraining LoRAs.
