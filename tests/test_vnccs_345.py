"""VNCCS 3.4.5 headless fix (2026-12-11): PoseStudio is UI-only.

Regression tests for the RunPod failure of 2026-12-10:
``matcha character --backend vnccs`` failed 0/3 at VNCCS_PoseStudio with
"Pose Studio frontend sync failed: Live capture timed out; old captures
cannot be used." Upstream source (ComfyUI_VNCCS_Utils,
nodes/pose_studio.py, 3.4.5) shows the node *always* requests a fresh
live browser capture when queued via the API and raises before reading
``pose_data`` — there is no API-compatible PoseStudio path. The fix
bypasses PoseStudio/PoseManager entirely: the pose plate is uploaded and
fed to the generator's plain IMAGE ``poses`` input via LoadImage, with
the lighting prompt as a literal string.

Also covered here: Control Center 3.4.5 rejects the old GGUF model, and
the RunPod side effect where per-pose ``additional_details`` rewrote the
registered character's stored config (upstream Cloner/Creator persist
``character_info`` on every run).
"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from matcha import preflight
from matcha.config import CharacterConfig, PoseOverride
from matcha.errors import GenerationError
from matcha.vnccs import (
    DEFAULT_CONTROL_CENTER_STATE,
    NODE_CHARACTER_CLONE_GENERATOR,
    NODE_CHARACTER_CLONER,
    NODE_CHARACTER_CREATOR,
    NODE_CHARACTER_GENERATOR,
    NODE_CLOTHES_DESIGNER,
    NODE_CLOTHES_GENERATOR,
    NODE_CONTROL_CENTER,
    NODE_LOAD_IMAGE,
    NODE_POSE_MANAGER,
    NODE_POSE_STUDIO,
    build_step1_cloner_prompt,
    build_step1_creator_prompt,
    build_step2_clothes_prompt,
    character_info_from_config,
    generate_pose,
    workflow_class_types,
)
from tests.test_vnccs import _kite_cfg, vnccs_object_info


def _object_info_without_posestudio(server, node):
    """A 3.4.5 server with VNCCS installed but no Utils PoseStudio."""
    if node in (NODE_POSE_STUDIO, NODE_POSE_MANAGER):
        return {}
    return vnccs_object_info(server, node)


class TestPoseStudioBypass:
    def test_no_graph_queues_posestudio_or_posemanager(self):
        cfg = _kite_cfg()
        graphs = [
            build_step1_creator_prompt(cfg, "neutral", seed=1),
            build_step1_cloner_prompt(cfg, "neutral", "ref.png", seed=1),
            build_step2_clothes_prompt(cfg, "neutral", "charcoal shirt"),
        ]
        for wf in graphs:
            types = workflow_class_types(wf)
            assert NODE_POSE_STUDIO not in types
            assert NODE_POSE_MANAGER not in types
            assert NODE_LOAD_IMAGE in types
            assert "pose_data" not in json.dumps(wf)
            assert "captured_images" not in json.dumps(wf)

    def test_generator_prompt_is_literal_lighting_string(self):
        cfg = _kite_cfg()
        for wf in (
            build_step1_creator_prompt(cfg, "smoking", seed=1),
            build_step1_cloner_prompt(cfg, "smoking", "ref.png", seed=1),
            build_step2_clothes_prompt(cfg, "smoking", "olive henley"),
        ):
            gen = next(
                n for n in wf.values()
                if n.get("class_type") in (
                    NODE_CHARACTER_GENERATOR,
                    NODE_CHARACTER_CLONE_GENERATOR,
                    NODE_CLOTHES_GENERATOR,
                )
            )
            prompt = gen["inputs"]["prompt"]
            assert isinstance(prompt, str)
            assert "Draw character from image2" in prompt

    def test_preflight_passes_without_posestudio(self):
        with mock.patch.object(
            preflight, "_object_info", _object_info_without_posestudio
        ), mock.patch.object(
            preflight, "fetch_system_stats", return_value={"devices": [{"type": "cpu"}]}
        ):
            status = preflight.validate_vnccs("x", require_cloner=True)
        assert status.required_ok
        assert status.cloner_ok
        assert status.creator_ok


class TestPosePlateUpload:
    def test_generate_pose_uploads_plate_once_and_reuses_it(self):
        cfg = CharacterConfig(
            name="s",
            description="1girl",
            poses=["idle"],
            pose_overrides={"idle": PoseOverride(outfit="red shirt")},
        )
        gen = mock.MagicMock()
        gen.upload_image.return_value = "matcha_vnccs_pose_s_idle.png"
        gen.generate_workflow.side_effect = [[b"step1"], [b"clothed"]]
        out = generate_pose(gen, cfg, "idle", seed=1, include_clothes=True)
        assert out == [b"clothed"]
        assert gen.upload_image.call_count == 1
        plate_bytes = gen.upload_image.call_args.args[0]
        assert plate_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        assert gen.upload_image.call_args.kwargs["filename"] == (
            "matcha_vnccs_pose_s_idle.png"
        )
        step1_wf, step2_wf = (
            c.args[0] for c in gen.generate_workflow.call_args_list
        )
        assert step1_wf["703"]["inputs"]["image"] == "matcha_vnccs_pose_s_idle.png"
        assert step2_wf["728"]["inputs"]["image"] == "matcha_vnccs_pose_s_idle.png"
        # The two graphs see the identical plate, and the generator
        # prompt still carries the pose wording.
        assert "red shirt" in step1_wf["798"]["inputs"]["prompt"]

    def test_generate_pose_upload_failure_is_loud(self):
        cfg = CharacterConfig(name="s", description="1girl", poses=["idle"])
        gen = mock.MagicMock()
        gen.upload_image.side_effect = GenerationError("upload failed")
        with pytest.raises(GenerationError, match="upload failed"):
            generate_pose(gen, cfg, "idle", seed=1)
        assert gen.generate_workflow.call_count == 0


class TestControlCenterQi2:
    def test_no_gguf_anywhere_in_default_state(self):
        # 3.4.5 rejects QIE2511 outright; the selected model/type/kind
        # must be QI2. (type_settings still carries a gguf *slot* from
        # the shipped workflow — that is not a model selection.)
        state = DEFAULT_CONTROL_CENTER_STATE
        assert state["selected_model"] == "Qwen Image 2.1 INT8 ConvRot"
        assert state["selected_type"] == "unet"
        assert state["active_kind"] == "QI2"
        assert "2511" not in json.dumps(state)
        assert "Qwen-Image-Edit" not in json.dumps(state)

    def test_yaml_steps_cfg_sync_to_qi2_params(self):
        cfg = _kite_cfg()
        wf = build_step1_creator_prompt(cfg, "neutral", seed=1)
        state = json.loads(wf["812"]["inputs"]["node_state"])
        assert state["model_params"]["steps"] == int(cfg.steps)
        assert state["model_params"]["cfg"] == float(cfg.cfg)
        assert state["model_params_by_kind"]["QI2"] == state["model_params"]


class TestCharacterConfigNotMutated:
    def test_outfit_and_pose_never_persisted_in_character_info(self):
        cfg = CharacterConfig(
            name="s",
            description="1boy, tan skin, buzz cut, reddish-orange eyes",
            poses=["neutral", "smoking"],
            outfit_families={"apron_bar": "charcoal shirt, dark buckle apron"},
            pose_overrides={
                "smoking": {
                    "family": "home_henley",
                    "prompt": "seated on a ledge, holding a cigarette",
                }
            },
        )
        neutral = character_info_from_config(cfg, pose="neutral", outfit="charcoal shirt")
        smoking = character_info_from_config(cfg, pose="smoking", outfit="olive henley")
        assert neutral == smoking
        assert "cigarette" not in neutral["additional_details"]
        assert "apron" not in neutral["additional_details"]
        assert "henley" not in neutral["additional_details"]
