"""VNCCS backend — wrap AHEKOT/ComfyUI_VNCCS, do not reimplement it.

STRATEGY.md: do not compete with VNCCS on generation. Same-face lock is
their pipeline (MIT). Matcha queues their shipped 3.4 graph via the same
ComfyUI ``/prompt`` API the txt2img path already uses, filling
``widget_data`` / ``node_state`` from YAML.

Verified node types (upstream repo, workflows
``VNCCS_3.4_Step1_CharacterCreator.json`` /
``VNCCS_3.4_Step1_CharacterCloner.json`` /
``VNCCS_3.4_Step2_CharacterClothes.json``, 2026-12-11):

* ``VNCCS_ControlCenter`` — shared ``VNCCS_PIPE``
* ``CharacterCloner`` — **same-face lock**: collage from an approved sprite
* ``CharacterCreatorV2`` — text/tag identity (**fallback**, not the lock)
* ``VNCCS_CharacterGenerator`` / ``VNCCS_CharacterCloneGenerator``
* ``ClothesDesigner`` / ``VNCCS_ClothesGenerator`` — outfit families

Headless pose plates (3.4.5): the shipped workflows route poses through
``VNCCS_PoseManager`` → ``VNCCS_PoseStudio`` (VNCCS Utils), but
PoseStudio's ``generate()`` *always* requests a fresh live capture from
the browser frontend when it runs under the API (``unique_id`` is always
set) and raises ``"Pose Studio frontend sync failed: Live capture timed
out; old captures cannot be used"`` if the browser does not answer within
150 s — before it ever looks at ``captured_images`` in ``pose_data``.
There is no API-compatible way to feed PoseStudio: it is UI-only by
design in 3.4.5, and the backend 3D renderer was removed. Matcha
therefore does **not** queue PoseStudio/PoseManager at all. The
generator's ``poses`` input is a plain ``IMAGE`` (it is fed straight to
the Qwen edit call as image1, character as image2), so Matcha uploads
its stick-figure pose plate with ``LoadImage`` and wires it directly
into the generator, with the lighting prompt as a literal STRING input.
That is the same pose image the UI path would have produced, minus the
3D mannequin render — pose-plate quality is the remaining unknown.

Sources:
https://github.com/AHEKOT/ComfyUI_VNCCS
https://github.com/AHEKOT/ComfyUI_VNCCS_Utils

Status: EXPERIMENTAL (2026-12-11), but now with a recorded live run:
on 2026-12-11 a RunPod RTX 4090 re-test passed — ``matcha character
--backend vnccs`` 3/3 poses (neutral/warm/crossed_arms, seed 42) plus
1 clothes pose (relaxed/home_henley), Kite's face consistent, poses
following the stick-figure plate, registered config unchanged. The
backend still fails preflight on Apple Silicon MPS by design. Treat
--backend vnccs as proven on CUDA for the Cloner path; the Step 2
clothes graph and the stick-figure pose plates are now also live-proven
for the tested poses. A Step 2 failure now raises instead of silently
returning Step 1 images (see generate_pose).
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw

from matcha.config import CharacterConfig
from matcha.errors import GenerationError
from matcha.prompts import pose_expression

# --- Verified class_type strings. Do not invent or rename. ---

NODE_CONTROL_CENTER = "VNCCS_ControlCenter"
NODE_CHARACTER_CREATOR = "CharacterCreatorV2"
NODE_CHARACTER_CLONER = "CharacterCloner"
# VNCCS 3.4.5: VNCCS_PoseStudio / VNCCS_PoseManager are UI-only — the
# Studio node always demands a live browser capture under the API and
# raises before reading pose_data, so Matcha never queues them. They are
# kept here only so old tests / callers can name the node that was
# removed, and so preflight can explain why it is no longer required.
NODE_POSE_STUDIO = "VNCCS_PoseStudio"
NODE_POSE_MANAGER = "VNCCS_PoseManager"
# Core ComfyUI node used instead: the pose plate is uploaded and fed
# straight into the generator's plain IMAGE ``poses`` input.
NODE_LOAD_IMAGE = "LoadImage"
NODE_CHARACTER_GENERATOR = "VNCCS_CharacterGenerator"
NODE_CHARACTER_CLONE_GENERATOR = "VNCCS_CharacterCloneGenerator"
NODE_CLOTHES_DESIGNER = "ClothesDesigner"
NODE_CLOTHES_GENERATOR = "VNCCS_ClothesGenerator"

# Shipped 3.4 workflow ids (VNCCS_3.4_Step1_CharacterCreator.json etc.)
ID_CONTROL_CENTER = "812"
ID_CHARACTER_CREATOR = "797"
ID_POSE_PLATE = "703"  # LoadImage (was VNCCS_PoseStudio in the 3.0 graph)
ID_CHARACTER_GENERATOR = "798"
ID_SAVE = "14"

# Step 1 Character Cloner ids
ID_CLONER_CONTROL = "771"
ID_CLONER = "774"
ID_CLONER_POSE_PLATE = "761"  # LoadImage
ID_CLONE_GENERATOR = "776"

# Step 2 clothes ids
ID_CLOTHES_CONTROL = "758"
ID_CLOTHES_DESIGNER = "753"
ID_CLOTHES_POSE_PLATE = "728"  # LoadImage
ID_CLOTHES_GENERATOR = "751"

# Shown whenever --backend vnccs is used: this backend is experimental.
# Do not present it as the general same-face lock until more live runs
# exist — one RunPod re-test (2026-12-11, RTX 4090, VNCCS 3.4.5) passed
# 3/3 poses + 1 clothes pose with Kite's face consistent, but that is
# one character on one CUDA box.
VNCCS_EXPERIMENTAL_WARNING = """\
EXPERIMENTAL: --backend vnccs (2026-12-11). One live RunPod re-test
passed (3/3 poses + 1 clothes pose, Kite, RTX 4090, VNCCS 3.4.5), so
the headless path is proven for that case — but it is still one
character on one CUDA box. It fails preflight on Apple Silicon MPS by
design — use a CUDA ComfyUI. Pose Studio is UI-only in VNCCS 3.4.5, so
Matcha feeds pose plates directly to the generator as images instead.
If the Step 2 clothes graph fails, the run now fails loudly instead of
silently returning Step 1 images.
"""
# Always required for any VNCCS queue.
CORE_VNCCS_NODES = (NODE_CONTROL_CENTER,)
# No VNCCS Utils nodes are required any more: the headless path bypasses
# VNCCS_PoseStudio / VNCCS_PoseManager entirely (see module docstring).
# A server that has the Utils pack installed still works — it is just
# not needed.
REQUIRED_VNCCS_UTILS_NODES = ()
# Same-face lock (primary).
CLONER_NODES = (NODE_CHARACTER_CLONER, NODE_CHARACTER_CLONE_GENERATOR)
# Text-only fallback — not a lock.
CREATOR_NODES = (NODE_CHARACTER_CREATOR, NODE_CHARACTER_GENERATOR)
# Backward-compatible alias used by older tests / preflight imports.
REQUIRED_VNCCS_NODES = CORE_VNCCS_NODES + CREATOR_NODES
CLOTHES_NODES = (NODE_CLOTHES_DESIGNER, NODE_CLOTHES_GENERATOR)

# Control Center companions (wiki Technical-Reference). CUDA-oriented;
# commonly fail or are unusable on Apple Silicon MPS.
CUDA_ORIENTED_COMPANIONS = (
    "FaceDetailer",
    "UltralyticsDetectorProvider",
    "SAMLoader",
)

REFERENCE_COPY_HINT = """\
Same-face lock is Character Cloner from a sandbox copy of an approved
sprite — not Character Creator from text, and not prompt+seed.

To fix: hand-copy the approved PNG out of your live game into the Matcha
refs folder. Never point reference: or --reference at the live game tree
(Matcha refuses to read it).

  mkdir -p refs
  # e.g. hand-copied from <your-live-game>/game/images/kite_male neutral.png
  # Copy it; do not --project your live game.
  cp "/path/to/hand-copied/kite_male neutral.png" refs/kite_male_neutral.png

Then: reference: ./refs/kite_male_neutral.png
  matcha character configs/kite_male.yaml --backend vnccs --poses neutral
"""

MPS_VNCCS_HINT = """\
This ComfyUI device is Apple Silicon MPS. VNCCS 3.4's Control Center
stack is CUDA-oriented (Qwen Image 2.1 INT8, Impact Pack / FaceDetailer,
SAM). Those companions commonly fail on MPS.

Matcha will not silently fall back to --backend txt2img / prompt+seed
and call that VNCCS. prompt+seed is not a lock. IP-Adapter stays off.

Use a CUDA ComfyUI for --backend vnccs, or pass --vnccs-allow-mps to
queue the real VNCCS nodes anyway (still Character Cloner / Creator —
still not txt2img; still may fail at runtime).
"""

CONTROL_CENTER_REPO = "MIUProject/VNCCS_v3.0"

# Shipped Control Center widget state, copied from the VNCCS 3.4
# Character Cloner workflow (VNCCS_3.4_Step1_CharacterCloner.json, node
# 771). Anything V5 stays on --backend txt2img. Do not pretend they are
# the same.
#
# 3.4.5 breaking change: Control Center *rejects* the old GGUF model —
# Qwen-Image-Edit-2511 (QIE2511) is "no longer supported. Select a QI2
# model in Control Center." (nodes/vnccs_control_center.py). The 3.4
# default is Qwen Image 2.1 INT8 ConvRot (unet, QI2 kind). Matcha's old
# GGUF state would have failed at the Control Center node even after a
# PoseStudio fix, so the state below follows the shipped 3.4 workflow
# exactly; only steps/cfg are overridden from YAML (see
# _control_center_node).
DEFAULT_CONTROL_CENTER_STATE = {
    "output_slot_names": [],
    "selected_model": "Qwen Image 2.1 INT8 ConvRot",
    "selected_type": "unet",
    "model_params": {"steps": 25, "cfg": 3, "sampler": "euler", "scheduler": "simple"},
    "type_settings": {
        "unet": {"weight_dtype": "default"},
        "gguf": {"dequant_dtype": "default"},
        "nunchaku": {
            "cpu_offload": "enable",
            "num_blocks_on_gpu": 1,
            "use_pin_memory": "disable",
        },
    },
    "loras": [],
    "selected_models": {"QI2:unet": "Qwen Image 2.1 INT8 ConvRot"},
    "collapsed": {"controlnet": True},
    "active_kind": "QI2",
    "selected_types_by_kind": {"QI2": "unet"},
    "model_params_by_kind": {
        "QI2": {"steps": 25, "cfg": 3, "sampler": "euler", "scheduler": "simple"}
    },
    "qi2_cache": {"device": "gpu", "dtype": "int8"},
}

INSTALL_HINT = """\
VNCCS nodes are not installed on this ComfyUI server.

Same-face lock requires VNCCS (MIT). Matcha will not silently fall back
to prompt+seed and call that consistent.

Install via ComfyUI Manager:
  1. Search and install: VNCCS - Visual Novel Character Creation Suite
  2. Restart ComfyUI
  3. Open a VNCCS 3.4 workflow, use Control Center to download the
     recommended Qwen Image 2.1 INT8 model + helper LoRAs

Manual (into ~/ComfyUI/custom_nodes/):
  https://github.com/AHEKOT/ComfyUI_VNCCS
  https://github.com/AHEKOT/ComfyUI_VNCCS_Utils

Wiki: Installation-and-Updates · Workflows-Overview · Technical-Workflow-Node-Map

Then: matcha character <yaml> --backend vnccs --dry-run

Trusted first success without VNCCS stays --lora none (txt2img).
That path is prompt+seed. It is not a same-face lock.
IP-Adapter and consistency_denoise < 1.0 stay off on Mac MPS.
"""
# --- Fresh-pod setup gaps (RunPod re-test 2026-12-11) -------------------
#
# Two things a fresh ComfyUI + VNCCS 3.4.5 install is missing that the
# Dec 10/11 runs tripped over. Neither is a VNCCS bug; both are setup
# the Control Center / UI does not do for you headlessly. Matcha checks
# for them (preflight.validate_seedvr2, ensure_costumes_for_poses) and
# fails loudly with the exact fix instead of dying mid-run.
#
# (a) SeedVR2 upscaler: VNCCS 3.4.5's Character Cloner hardcodes this
# upscaler, but the Control Center does not list or offer SeedVR, and
# VNCCS's own auto-download does not trigger headlessly. Run 1 of the
# re-test failed 0/3 with "upscaler model seedvr2_3b_fp8_e4m3fn not
# found in models/diffusion_models". The fix was to download the exact
# files VNCCS pins from Hugging Face. Matcha does NOT auto-download
# them (3.9 GB total, and a silent multi-GB download is not a safe
# default) — preflight reports them missing with these instructions.
SEEDVR2_UPSCALER_FILE = "seedvr2_3b_fp8_e4m3fn.safetensors"
SEEDVR2_UPSCALER_BYTES = 3_392_794_232
SEEDVR2_UPSCALER_DIR = "models/diffusion_models"
SEEDVR2_VAE_FILE = "ema_vae_fp16.safetensors"
SEEDVR2_VAE_BYTES = 501_324_814
SEEDVR2_VAE_DIR = "models/vae"
SEEDVR2_HF_REPO = "Comfy-Org/SeedVR2"
SEEDVR2_HF_REVISION = "a457bf495efbd40ea92f699f7d2b5d2febeca176"

SEEDVR2_DOWNLOAD_HINT = f"""\
VNCCS 3.4.5's Character Cloner needs the SeedVR2 upscaler, which the
VNCCS Control Center does not offer and which does not auto-download
headlessly. Download the exact files VNCCS pins
(Hugging Face {SEEDVR2_HF_REPO} @ {SEEDVR2_HF_REVISION[:12]}):

  cd <ComfyUI root>
  curl -L -o {SEEDVR2_UPSCALER_DIR}/{SEEDVR2_UPSCALER_FILE} \\
    https://huggingface.co/{SEEDVR2_HF_REPO}/resolve/{SEEDVR2_HF_REVISION}/{SEEDVR2_UPSCALER_FILE}
  curl -L -o {SEEDVR2_VAE_DIR}/{SEEDVR2_VAE_FILE} \\
    https://huggingface.co/{SEEDVR2_HF_REPO}/resolve/{SEEDVR2_HF_REVISION}/{SEEDVR2_VAE_FILE}

Expected sizes: {SEEDVR2_UPSCALER_FILE} ~3.4 GB, {SEEDVR2_VAE_FILE} ~0.5 GB.
Then restart ComfyUI and re-run. Or run `matcha vnccs-setup` to check
both files (and the costumes below) before generating.
"""

# (b) Costumes: ClothesDesigner fails with "Costume '<name>' no longer
# exists" unless the costume already exists — a Sprites/<costume>/ dir
# plus a costume-info entry in the character's stored config. On the
# re-test the character had only Naked/Original, so Step 2 failed 0/3
# until apron_bar (then home_henley) was created with VNCCS's own
# ensure_costume_structure / save_costume_info. Matcha cannot create a
# costume on a *remote* ComfyUI over the API — there is no such
# endpoint — so when Matcha runs on the same machine as ComfyUI, pass
# --vnccs-comfyui-dir and Matcha creates the missing costume dirs +
# config entries itself (ensure_costumes_for_poses, same shape as
# VNCCS's own helpers); otherwise it fails loudly before Step 2 with
# the exact fix. See `matcha vnccs-setup`.
COSTUME_FIX_HINT = """\
ClothesDesigner needs the costume to exist before Step 2 runs: a
Sprites/<costume>/ directory plus a costume-info entry in the
character's stored config (output/VNCCS/Characters/<name>/
<name>_config.json). On a fresh pod the character only has
Naked/Original, so every outfit family fails until its costume is
created. Fix (on the ComfyUI machine): create it with VNCCS's own
ensure_costume_structure / save_costume_info helpers, as done on the
Dec 11 RunPod pod, using the outfit text from your YAML — or, if
Matcha runs on the same machine as ComfyUI:

  matcha vnccs-setup <config.yaml> --comfyui-dir <ComfyUI root>

which creates the missing costume dirs + config entries for every
pose in the YAML. Then re-run.
"""


@dataclass
class VNCCSStatus:
    """What the live /object_info actually registered."""

    required_ok: bool
    missing_required: list[str] = field(default_factory=list)
    clothes_ok: bool = False
    cloner_ok: bool = False
    creator_ok: bool = False
    device: str = "unknown"
    cuda_companions: list[str] = field(default_factory=list)
    missing_optional: list[str] = field(default_factory=list)
    used_cloner: bool = False


def split_tags(description: str) -> list[str]:
    return [t.strip() for t in description.split(",") if t.strip()]


def infer_sex(tags: list[str], description: str) -> str:
    blob = " ".join(tags).lower() + " " + description.lower()
    if re.search(r"\b(1boy|male|man|guy)\b", blob):
        return "male"
    if re.search(r"\b(1girl|female|woman|girl)\b", blob):
        return "female"
    return "female"


def infer_age(description: str) -> int:
    # CharacterCreatorV2 defaults to 18; kite is "young man" — adult.
    if re.search(r"\byoung man\b|\b1boy\b|\bman\b", description.lower()):
        return 22
    return 18


def _join_matching(tags: list[str], predicate) -> str:
    return ", ".join(t for t in tags if predicate(t.lower()))


def character_info_from_config(
    cfg: CharacterConfig,
    *,
    pose: Optional[str] = None,
    outfit: Optional[str] = None,
) -> dict:
    """Map YAML identity to CharacterCreatorV2 / CharacterCloner fields.

    Identity only — deliberately NOT pose- or outfit-specific.

    Upstream ``CharacterCloner.process()`` / ``CharacterCreatorV2`` load
    the registered character's stored config and ``config.update()`` it
    with the ``character_info`` sent in ``widget_data``, then save it
    back. On the 2026-12-10 RunPod test Matcha sent per-pose
    ``additional_details`` (pose prompt + outfit) here, so every pose
    rewrote the registered character's config — the stored
    ``additional_details`` drifted from neutral to warm wording pose by
    pose. Pose/outfit wording now lives only in the generator lighting
    prompt (``lighting_prompt_for_pose``) and the Step 2 clothes prompt,
    which are per-run strings and are never persisted. ``pose`` /
    ``outfit`` stay in the signature so existing callers do not change;
    they are accepted and ignored.
    """
    _ = (pose, outfit)  # identity only; see docstring — never persisted
    tags = split_tags(cfg.description)
    hair = _join_matching(
        tags,
        lambda t: "hair" in t or "bang" in t or "buzz" in t or "ponytail" in t,
    )
    eyes = _join_matching(tags, lambda t: "eye" in t)
    skin = _join_matching(
        tags,
        lambda t: "skin" in t or t in {"tan", "olive", "pale", "fair", "dark"},
    )
    race = _join_matching(tags, lambda t: t in {"human", "elf", "oni", "demon"})
    extras = []
    skip = {"1boy", "1girl", "solo"}
    for t in tags:
        low = t.lower()
        if low in skip:
            continue
        if t in (hair, eyes, skin, race):
            continue
        if "hair" in low or "bang" in low or "buzz" in low:
            continue
        if "eye" in low or "skin" in low:
            continue
        extras.append(t)
    return {
        "sex": infer_sex(tags, cfg.description),
        "age": infer_age(cfg.description),
        "race": race or "human",
        "skin_color": skin,
        "hair": hair,
        "eyes": eyes,
        "face": "",
        "body": "",
        "additional_details": ", ".join(extras),
        "nsfw": False,
        "aesthetics": "masterpiece, visual novel style, cel shaded",
        "negative_prompt": cfg.negative_prompt,
        "lora_prompt": "",
        "background_color": "Green",
        "name": cfg.name,
        "seed": int(cfg.seed or 0),
    }


def creator_widget_data(
    cfg: CharacterConfig,
    *,
    pose: Optional[str] = None,
    outfit: Optional[str] = None,
    seed: Optional[int] = None,
) -> dict:
    info = character_info_from_config(cfg, pose=pose, outfit=outfit)
    run_seed = int(seed if seed is not None else (cfg.seed or 0))
    info["seed"] = run_seed
    return {
        "preview_valid": False,
        "preview_source": "gen",
        "character": cfg.name,
        "character_info": info,
        "gen_settings": {
            "generation_mode": "illustrious",
            "ckpt_name": cfg.checkpoint,
            "sampler": "euler",
            "scheduler": "normal",
            "steps": int(cfg.steps),
            "cfg": float(cfg.cfg),
            "seed": run_seed,
            "seed_mode": "fixed",
            "dmd_lora_name": "",
            "dmd_lora_strength": 0,
            "age_lora_name": "",
            "lora_stack": [],
            "turbo_enabled": False,
        },
    }


def cloner_widget_data(
    cfg: CharacterConfig,
    source_filename: str,
    *,
    pose: Optional[str] = None,
    outfit: Optional[str] = None,
) -> dict:
    info = character_info_from_config(cfg, pose=pose, outfit=outfit)
    return {
        "character": cfg.name,
        "character_info": info,
        "source_images": [{"name": source_filename, "subfolder": "", "type": "input"}],
    }


def costume_name_for_pose(cfg: CharacterConfig, pose: str) -> str:
    """Costume name Step 2 derives for a pose: the pose's outfit family,
    sanitised the same way ClothesDesigner expects it (apron_bar,
    home_henley, …). Falls back to the pose name when no family is set."""
    ov = cfg.pose_overrides.get(pose)
    family = (ov.family if ov else None) or pose
    return re.sub(r"[^A-Za-z0-9_-]+", "_", family).strip("_") or pose


def clothes_widget_data(
    cfg: CharacterConfig,
    pose: str,
    outfit: str,
) -> dict:
    costume = costume_name_for_pose(cfg, pose)
    return {
        "character": cfg.name,
        "costume": costume,
        "activeTab": "generate",
        "costume_info": {
            "top": outfit.strip(),
            "bottom": "",
            "shoes": "",
            "head": "",
            "face": "",
        },
        "gen_settings": {"background_color": "Green"},
    }


def ensure_costume_on_disk(
    comfyui_dir,
    character_name: str,
    costume: str,
    outfit_text: str,
) -> Path:
    """Create a missing VNCCS costume on disk, same shape as VNCCS's own
    ensure_costume_structure / save_costume_info did on the Dec 11 pod.

    Creates ``output/VNCCS/Characters/<name>/Sprites/<costume>/`` under
    ``comfyui_dir`` and, if the character's stored config
    ``<name>_config.json`` already exists there, adds a costume entry
    (``costumes[<costume>]`` with the same top/bottom/shoes/head/face
    fields ClothesDesigner reads) so ``require_existing_costume`` passes.
    If no stored config exists yet (character not registered), only the
    directory is created — VNCCS creates the config on first registration.
    Idempotent: calling it twice leaves the same directory and entry.
    Returns the costume directory. This is the local-filesystem half of
    the costume fix; it only works when Matcha runs on the same machine
    as ComfyUI (see --vnccs-comfyui-dir / `matcha vnccs-setup`). On a
    remote ComfyUI there is no API to create a costume — preflight /
    Step 2 fail loudly with COSTUME_FIX_HINT instead.
    """
    root = Path(comfyui_dir).expanduser()
    char_dir = root / "output" / "VNCCS" / "Characters" / character_name
    costume_dir = char_dir / "Sprites" / costume
    costume_dir.mkdir(parents=True, exist_ok=True)
    config_path = char_dir / f"{character_name}_config.json"
    if config_path.is_file():
        try:
            data = json.loads(config_path.read_text())
        except (OSError, ValueError):
            return costume_dir
        if isinstance(data, dict):
            costumes = data.get("costumes")
            if not isinstance(costumes, dict):
                costumes = {}
                data["costumes"] = costumes
            entry = costumes.get(costume)
            if not isinstance(entry, dict):
                entry = {}
                costumes[costume] = entry
            entry.setdefault("top", outfit_text.strip())
            entry.setdefault("bottom", "")
            entry.setdefault("shoes", "")
            entry.setdefault("head", "")
            entry.setdefault("face", "")
            config_path.write_text(json.dumps(data, indent=2))
    return costume_dir


def ensure_costumes_for_poses(
    comfyui_dir,
    cfg: CharacterConfig,
    poses: list[str],
) -> list[str]:
    """Ensure the costume for every pose that has an outfit, on disk.

    Returns the costume names ensured (deduplicated, in pose order).
    Poses with no outfit are skipped — they never reach Step 2.
    """
    ensured: list[str] = []
    for pose in poses:
        outfit = cfg.outfit_for(pose)
        if not outfit:
            continue
        costume = costume_name_for_pose(cfg, pose)
        ensure_costume_on_disk(comfyui_dir, cfg.name, costume, outfit)
        if costume not in ensured:
            ensured.append(costume)
    return ensured


def generator_widget_data(cfg: CharacterConfig) -> dict:
    return {
        "character_name": cfg.name,
        "nsfw_enabled": False,
    }


def lighting_prompt_for_pose(cfg: CharacterConfig, pose: str) -> str:
    ov = cfg.pose_overrides.get(pose)
    extra = (ov.prompt if ov else None) or pose_expression(pose)
    outfit = cfg.outfit_for(pose) or ""
    bits = ["Draw character from image2", extra.strip()]
    if outfit:
        bits.append(outfit.strip())
    return "\n".join(b for b in bits if b)


def pose_plate_png(pose: str, width: int = 512, height: int = 512) -> bytes:
    """Simple standing-figure plate, fed to the generator as a plain image.

    VNCCS 3.4.5: ``VNCCS_PoseStudio`` always demands a live browser
    capture under the API and raises before reading ``pose_data``, so
    there is no headless PoseStudio path. The generator's ``poses``
    input is a plain ``IMAGE`` (fed to the Qwen edit call as image1,
    character as image2), so this plate is uploaded with ``LoadImage``
    and wired straight into the generator. It is a stick figure, not a
    3D mannequin render — whether Qwen follows it as well as the UI's
    Pose Studio captures is unverified and is the thing a live re-test
    has to settle.
    """
    im = Image.new("RGB", (width, height), (255, 255, 255))
    d = ImageDraw.Draw(im)
    cx = width // 2
    head_r = max(18, width // 14)
    head_y = int(height * 0.18)
    d.ellipse(
        [cx - head_r, head_y - head_r, cx + head_r, head_y + head_r],
        outline=(20, 20, 20),
        width=4,
    )
    body_top = head_y + head_r + 4
    body_bot = int(height * 0.78)
    d.line([(cx, body_top), (cx, body_bot)], fill=(20, 20, 20), width=5)
    key = pose.strip().lower()
    if key == "crossed_arms":
        mid = (body_top + body_bot) // 2
        d.line([(cx - 70, mid + 20), (cx + 50, mid - 10)], fill=(20, 20, 20), width=5)
        d.line([(cx + 70, mid + 20), (cx - 50, mid + 8)], fill=(20, 20, 20), width=5)
    elif key == "smoking":
        d.line([(cx, body_top + 30), (cx + 90, body_top + 10)], fill=(20, 20, 20), width=5)
        d.line([(cx, body_top + 40), (cx - 70, body_bot - 20)], fill=(20, 20, 20), width=5)
        d.line([(cx + 90, body_top + 10), (cx + 120, body_top)], fill=(80, 80, 80), width=2)
    else:
        d.line([(cx, body_top + 40), (cx - 70, body_bot - 40)], fill=(20, 20, 20), width=5)
        d.line([(cx, body_top + 40), (cx + 70, body_bot - 40)], fill=(20, 20, 20), width=5)
    d.line([(cx, body_bot), (cx - 40, height - 12)], fill=(20, 20, 20), width=5)
    d.line([(cx, body_bot), (cx + 40, height - 12)], fill=(20, 20, 20), width=5)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _control_center_node(cfg: CharacterConfig) -> dict:
    state = dict(DEFAULT_CONTROL_CENTER_STATE)
    params = dict(state.get("model_params") or {})
    params["steps"] = int(cfg.steps)
    params["cfg"] = float(cfg.cfg)
    state["model_params"] = params
    # Keep the per-kind params in sync: Control Center reads
    # model_params_by_kind["QI2"] for the QI2 model.
    by_kind = dict(state.get("model_params_by_kind") or {})
    by_kind["QI2"] = dict(params)
    state["model_params_by_kind"] = by_kind
    return {
        "class_type": NODE_CONTROL_CENTER,
        "inputs": {
            "repo_id": CONTROL_CENTER_REPO,
            "node_state": json.dumps(state, separators=(",", ":")),
        },
    }


def _save_image_node(from_id: str, output_index: int, prefix: str) -> dict:
    return {
        "class_type": "SaveImage",
        "inputs": {
            "images": [from_id, output_index],
            "filename_prefix": prefix,
        },
    }


def _pose_plate_node(pose_filename: str) -> dict:
    """LoadImage for the uploaded pose plate.

    VNCCS 3.4.5's PoseStudio is UI-only (live browser capture, no API
    path), so the plate is fed to the generator directly: the generator's
    ``poses`` input is a plain IMAGE. ``pose_filename`` is the name
    ComfyUI's ``/upload/image`` returned for the plate PNG.
    """
    return {
        "class_type": NODE_LOAD_IMAGE,
        "inputs": {"image": pose_filename},
    }


def build_step1_creator_prompt(
    cfg: CharacterConfig,
    pose: str,
    *,
    seed: int,
    outfit: Optional[str] = None,
    pose_filename: str = "matcha_vnccs_pose.png",
) -> dict:
    """API prompt matching shipped Step 1 Character Creator connections.

    Headless (3.4.5): no PoseStudio/PoseManager — the pose plate is a
    LoadImage wired straight into the generator, and the lighting prompt
    is a literal STRING input (the shipped workflow gets it from
    PoseManager's ``lighting_prompt`` output; same value, no live
    capture needed).
    """
    if outfit is None:
        outfit = cfg.outfit_for(pose)
    creator = creator_widget_data(cfg, pose=pose, outfit=outfit, seed=seed)
    return {
        ID_CONTROL_CENTER: _control_center_node(cfg),
        ID_CHARACTER_CREATOR: {
            "class_type": NODE_CHARACTER_CREATOR,
            "inputs": {
                "widget_data": json.dumps(creator, ensure_ascii=False),
            },
        },
        ID_POSE_PLATE: _pose_plate_node(pose_filename),
        ID_CHARACTER_GENERATOR: {
            "class_type": NODE_CHARACTER_GENERATOR,
            "inputs": {
                "poses": [ID_POSE_PLATE, 0],
                "character": [ID_CHARACTER_CREATOR, 0],
                "pipe": [ID_CONTROL_CENTER, 0],
                "prompt": lighting_prompt_for_pose(cfg, pose),
                "background": [ID_CHARACTER_CREATOR, 2],
                "sheets_path": [ID_CHARACTER_CREATOR, 1],
                "widget_data": json.dumps(generator_widget_data(cfg)),
            },
        },
        ID_SAVE: _save_image_node(ID_CHARACTER_GENERATOR, 2, "matcha_vnccs"),
    }


def build_step1_cloner_prompt(
    cfg: CharacterConfig,
    pose: str,
    source_filename: str,
    *,
    seed: int,
    outfit: Optional[str] = None,
    pose_filename: str = "matcha_vnccs_pose.png",
) -> dict:
    """API prompt matching shipped Step 1 Character Cloner connections.

    Headless (3.4.5): see build_step1_creator_prompt — LoadImage pose
    plate + literal lighting prompt, no PoseStudio/PoseManager.
    """
    if outfit is None:
        outfit = cfg.outfit_for(pose)
    _ = seed  # seed lives on Control Center / generator widget, not cloner
    return {
        ID_CLONER_CONTROL: _control_center_node(cfg),
        ID_CLONER: {
            "class_type": NODE_CHARACTER_CLONER,
            "inputs": {
                "widget_data": json.dumps(
                    cloner_widget_data(
                        cfg, source_filename, pose=pose, outfit=outfit
                    ),
                    ensure_ascii=False,
                ),
            },
        },
        ID_CLONER_POSE_PLATE: _pose_plate_node(pose_filename),
        ID_CLONE_GENERATOR: {
            "class_type": NODE_CHARACTER_CLONE_GENERATOR,
            "inputs": {
                "poses": [ID_CLONER_POSE_PLATE, 0],
                "character": [ID_CLONER, 0],
                "pipe": [ID_CLONER_CONTROL, 0],
                "prompt": lighting_prompt_for_pose(cfg, pose),
                "background": [ID_CLONER, 2],
                "sheets_path": [ID_CLONER, 1],
                "widget_data": json.dumps(generator_widget_data(cfg)),
            },
        },
        ID_SAVE: _save_image_node(ID_CLONE_GENERATOR, 0, "matcha_vnccs_clone"),
    }


def build_step2_clothes_prompt(
    cfg: CharacterConfig,
    pose: str,
    outfit: str,
    *,
    pose_filename: str = "matcha_vnccs_pose.png",
) -> dict:
    """API prompt matching shipped Step 2 Character Clothes connections.

    Headless (3.4.5): see build_step1_creator_prompt — LoadImage pose
    plate + literal lighting prompt, no PoseStudio/PoseManager.
    """
    return {
        ID_CLOTHES_CONTROL: _control_center_node(cfg),
        ID_CLOTHES_DESIGNER: {
            "class_type": NODE_CLOTHES_DESIGNER,
            "inputs": {
                "pipe": [ID_CLOTHES_CONTROL, 0],
                "widget_data": json.dumps(
                    clothes_widget_data(cfg, pose, outfit), ensure_ascii=False
                ),
            },
        },
        ID_CLOTHES_POSE_PLATE: _pose_plate_node(pose_filename),
        ID_CLOTHES_GENERATOR: {
            "class_type": NODE_CLOTHES_GENERATOR,
            "inputs": {
                "poses": [ID_CLOTHES_POSE_PLATE, 0],
                "character": [ID_CLOTHES_DESIGNER, 0],
                "pipe": [ID_CLOTHES_CONTROL, 0],
                "prompt": lighting_prompt_for_pose(cfg, pose),
                "background": [ID_CLOTHES_DESIGNER, 2],
                "sheets_path": [ID_CLOTHES_DESIGNER, 1],
                "widget_data": json.dumps(generator_widget_data(cfg)),
            },
        },
        ID_SAVE: _save_image_node(ID_CLOTHES_GENERATOR, 0, "matcha_vnccs_clothes"),
    }


def workflow_class_types(workflow: dict) -> set[str]:
    return {
        str(node.get("class_type"))
        for node in workflow.values()
        if isinstance(node, dict)
    }


def generate_pose(
    generator,
    cfg: CharacterConfig,
    pose: str,
    *,
    seed: int,
    clone_filename: Optional[str] = None,
    include_clothes: bool = False,
    on_progress=None,
    wait_timeout: Optional[float] = None,
) -> list[bytes]:
    """Queue the VNCCS graph for one pose. Does not enable IPA or img2img.

    Headless (3.4.5): the pose plate is uploaded first and fed to the
    generator as a plain image (LoadImage) — VNCCS_PoseStudio always
    demands a live browser capture under the API and cannot be used
    headless. Step 2 (clothes) failure is LOUD: if the clothes graph
    errors or produces no images, this raises GenerationError instead of
    silently returning the Step 1 (unclothed/base) images — returning
    those with exit code 0 previously told the user clothes had run
    when they had not. Callers that want Step 1 only should pass
    include_clothes=False.
    """
    outfit = cfg.outfit_for(pose)
    # Upload once per pose; the same server filename feeds Step 1 and
    # Step 2, so the two graphs see the identical pose plate.
    pose_filename = generator.upload_image(
        pose_plate_png(pose, width=cfg.width, height=cfg.height),
        filename=f"matcha_vnccs_pose_{cfg.name}_{pose}.png",
    )
    if clone_filename:
        step1 = build_step1_cloner_prompt(
            cfg, pose, clone_filename, seed=seed, outfit=outfit,
            pose_filename=pose_filename,
        )
    else:
        step1 = build_step1_creator_prompt(
            cfg, pose, seed=seed, outfit=outfit,
            pose_filename=pose_filename,
        )
    images = generator.generate_workflow(
        step1, on_progress=on_progress, wait_timeout=wait_timeout
    )
    if include_clothes and outfit:
        try:
            clothed = generator.generate_workflow(
                build_step2_clothes_prompt(
                    cfg, pose, outfit, pose_filename=pose_filename
                ),
                on_progress=on_progress,
                wait_timeout=wait_timeout,
            )
        except GenerationError as e:
            costume = costume_name_for_pose(cfg, pose)
            raise GenerationError(
                f"VNCCS Step 2 (clothes) failed for pose {pose!r} "
                f"(outfit {outfit!r}, costume {costume!r}): {e}. Step 1 "
                "images were generated but are NOT returned — the "
                "requested clothed sprites do not exist. If the server "
                f"said the costume {costume!r} does not exist, that is "
                "the fresh-pod gap from the Dec 11 re-test, not a "
                "generation failure: create the costume first "
                "(see COSTUME_FIX_HINT / `matcha vnccs-setup`), or "
                "re-run without the clothes step."
            ) from e
        if not clothed:
            raise GenerationError(
                f"VNCCS Step 2 (clothes) produced no images for pose "
                f"{pose!r} (outfit {outfit!r}). Step 1 images were "
                "generated but are NOT returned — the requested clothed "
                "sprites do not exist."
            )
        return clothed
    return images
