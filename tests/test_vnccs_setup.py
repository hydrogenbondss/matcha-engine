"""Fresh-pod VNCCS setup handling (RunPod re-test 2026-12-11).

Two gaps killed runs 1 and 2 of the re-test, both setup, neither a
VNCCS bug:
(a) the Cloner hardcodes the SeedVR2 upscaler, which the Control
    Center does not offer and which does not auto-download headlessly;
(b) ClothesDesigner fails with "Costume '<name>' no longer exists"
    unless the costume already exists on the pod.

Covered here: SeedVR2 preflight via the API (listed absence fails
loudly with the download hint, unlisted loaders only warn), costume
naming, on-disk costume creation, `matcha vnccs-setup`, and the Step 2
failure message pointing at the costume fix.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from typer.testing import CliRunner

from matcha import preflight, vnccs
from matcha.cli import app
from matcha.config import CharacterConfig
from matcha.errors import GenerationError, PreflightError
from matcha.vnccs import (
    SEEDVR2_HF_REPO,
    SEEDVR2_UPSCALER_FILE,
    SEEDVR2_VAE_FILE,
    costume_name_for_pose,
    ensure_costume_on_disk,
    ensure_costumes_for_poses,
)
from tests.test_vnccs import _kite_cfg, vnccs_object_info


def _seedvr2_object_info(server, node):
    """VNCCS nodes + loaders listing the SeedVR2 files."""
    info = vnccs_object_info(server, node)
    if node == "UNETLoader":
        return {"UNETLoader": {"input": {"required": {"unet_name": [[SEEDVR2_UPSCALER_FILE], {}]}}}}
    if node == "VAELoader":
        return {"VAELoader": {"input": {"required": {"vae_name": [[SEEDVR2_VAE_FILE], {}]}}}}
    return info


def _seedvr2_missing_object_info(server, node):
    """Loaders present, SeedVR2 files not listed — a listed absence."""
    info = vnccs_object_info(server, node)
    if node == "UNETLoader":
        return {"UNETLoader": {"input": {"required": {"unet_name": [["other_model.safetensors"], {}]}}}}
    if node == "VAELoader":
        return {"VAELoader": {"input": {"required": {"vae_name": [["other_vae.safetensors"], {}]}}}}
    return info


class TestSeedVR2Preflight:
    def test_files_listed_pass(self):
        with mock.patch.object(preflight, "_object_info", _seedvr2_object_info):
            status = preflight.validate_seedvr2("x")
        assert status.ok is True
        assert status.missing == []
        assert status.unknown is False

    def test_listed_absence_fails_with_download_hint(self):
        with mock.patch.object(preflight, "_object_info", _seedvr2_missing_object_info):
            with pytest.raises(PreflightError) as exc:
                preflight.validate_seedvr2("x")
        text = str(exc.value)
        assert SEEDVR2_UPSCALER_FILE in text
        assert SEEDVR2_VAE_FILE in text
        assert SEEDVR2_HF_REPO in text
        assert "models/diffusion_models" in text
        assert "models/vae" in text
        assert "vnccs-setup" in text

    def test_unlisted_loaders_are_unknown_not_an_error(self):
        # The existing VNCCS fixtures do not register UNETLoader /
        # VAELoader at all — that must warn in the CLI, not fail.
        with mock.patch.object(preflight, "_object_info", vnccs_object_info):
            status = preflight.validate_seedvr2("x")
        assert status.ok is False
        assert status.unknown is True
        assert status.missing == []


class TestCostumeNaming:
    def test_family_name_is_costume_name(self):
        cfg = _kite_cfg()
        assert costume_name_for_pose(cfg, "neutral") == "apron_bar"
        assert costume_name_for_pose(cfg, "smoking") == "home_henley"

    def test_pose_without_family_falls_back_to_pose(self):
        cfg = CharacterConfig(name="s", description="1girl", poses=["idle"])
        assert costume_name_for_pose(cfg, "idle") == "idle"


class TestEnsureCostumeOnDisk:
    def test_creates_dir_and_config_entry(self, tmp_path):
        comfyui = tmp_path / "ComfyUI"
        char_dir = comfyui / "output" / "VNCCS" / "Characters" / "kite_male"
        char_dir.mkdir(parents=True)
        (char_dir / "kite_male_config.json").write_text(
            json.dumps({"name": "kite_male", "costumes": {"Naked": {}}})
        )
        out = ensure_costume_on_disk(
            comfyui, "kite_male", "apron_bar", "charcoal shirt, dark buckle apron"
        )
        assert out == char_dir / "Sprites" / "apron_bar"
        assert out.is_dir()
        data = json.loads((char_dir / "kite_male_config.json").read_text())
        assert data["costumes"]["Naked"] == {}
        assert data["costumes"]["apron_bar"]["top"] == "charcoal shirt, dark buckle apron"

    def test_idempotent_second_call(self, tmp_path):
        comfyui = tmp_path / "ComfyUI"
        ensure_costume_on_disk(comfyui, "kite_male", "apron_bar", "charcoal shirt")
        ensure_costume_on_disk(comfyui, "kite_male", "apron_bar", "charcoal shirt")
        assert (comfyui / "output" / "VNCCS" / "Characters" / "kite_male" / "Sprites" / "apron_bar").is_dir()

    def test_no_stored_config_still_creates_dir(self, tmp_path):
        comfyui = tmp_path / "ComfyUI"
        out = ensure_costume_on_disk(comfyui, "kite_male", "home_henley", "olive henley")
        assert out.is_dir()
        assert not (comfyui / "output" / "VNCCS" / "Characters" / "kite_male" / "kite_male_config.json").exists()

    def test_ensure_costumes_for_poses_dedupes_and_skips_outfitless(self, tmp_path):
        cfg = _kite_cfg()
        ensured = ensure_costumes_for_poses(tmp_path, cfg, ["neutral", "smoking", "neutral"])
        assert ensured == ["apron_bar", "home_henley"]
        assert (tmp_path / "output" / "VNCCS" / "Characters" / "kite_male" / "Sprites" / "apron_bar").is_dir()
        assert (tmp_path / "output" / "VNCCS" / "Characters" / "kite_male" / "Sprites" / "home_henley").is_dir()


class TestVnccsSetupCommand:
    def _write_config(self, tmp_path):
        from tests.test_quality_looksheet import _write_char_yaml

        return _write_char_yaml(
            tmp_path / "char.yaml",
            ["neutral", "smoking"],
            extra=(
                "outfit_families:\n"
                "  apron_bar: charcoal shirt, dark buckle apron\n"
                "  home_henley: olive henley, no apron\n"
                "pose_overrides:\n"
                "  neutral: {family: apron_bar}\n"
                "  smoking: {family: home_henley}\n"
            ),
        )

    def test_setup_ok_when_seedvr2_present(self, tmp_path):
        comfyui = tmp_path / "ComfyUI"
        (comfyui / "models" / "diffusion_models").mkdir(parents=True)
        (comfyui / "models" / "vae").mkdir(parents=True)
        # Both files are gigabytes; write sparse files of the right
        # size instead of real bytes.
        upscaler = comfyui / "models" / "diffusion_models" / SEEDVR2_UPSCALER_FILE
        with open(upscaler, "wb") as f:
            f.truncate(3_392_794_232)
        vae = comfyui / "models" / "vae" / SEEDVR2_VAE_FILE
        with open(vae, "wb") as f:
            f.truncate(501_324_814)
        cfg = self._write_config(tmp_path)
        with mock.patch.object(preflight, "_object_info", _seedvr2_object_info):
            result = CliRunner().invoke(
                app, ["vnccs-setup", str(cfg), "--comfyui-dir", str(comfyui)]
            )
        assert result.exit_code == 0, result.output
        assert "Costumes ensured" in result.output
        assert "apron_bar" in result.output
        assert (comfyui / "output" / "VNCCS" / "Characters" / "kite_male" / "Sprites" / "apron_bar").is_dir()

    def test_setup_fails_when_seedvr2_missing(self, tmp_path):
        comfyui = tmp_path / "ComfyUI"
        comfyui.mkdir()
        cfg = self._write_config(tmp_path)
        with mock.patch.object(preflight, "_object_info", _seedvr2_missing_object_info):
            result = CliRunner().invoke(
                app, ["vnccs-setup", str(cfg), "--comfyui-dir", str(comfyui)]
            )
        assert result.exit_code == 1
        assert SEEDVR2_UPSCALER_FILE in result.output
        assert SEEDVR2_HF_REPO in result.output
        # Costumes are still created even when SeedVR2 is missing.
        assert (comfyui / "output" / "VNCCS" / "Characters" / "kite_male" / "Sprites" / "apron_bar").is_dir()

    def test_setup_missing_comfyui_dir_is_an_error(self, tmp_path):
        cfg = self._write_config(tmp_path)
        result = CliRunner().invoke(
            app, ["vnccs-setup", str(cfg), "--comfyui-dir", str(tmp_path / "nope")]
        )
        assert result.exit_code == 1
        assert "ComfyUI root not found" in result.output


class TestStep2CostumeFailureMessage:
    def test_step2_error_names_costume_and_setup_command(self):
        cfg = _kite_cfg()
        gen = mock.MagicMock()
        gen.upload_image.return_value = "plate.png"
        gen.generate_workflow.side_effect = [
            [b"step1"],
            GenerationError("Costume 'apron_bar' no longer exists."),
        ]
        with pytest.raises(GenerationError) as exc:
            vnccs.generate_pose(gen, cfg, "neutral", seed=1, include_clothes=True)
        text = str(exc.value)
        assert "apron_bar" in text
        assert "vnccs-setup" in text
        assert "costume" in text.lower()
