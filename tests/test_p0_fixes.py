"""P0 regression tests (audit 2026-12-10, fixes 2026-12-10).

Covers: deploy-path bugs (single-dimension resize, --images-subdir
script paths, empty poses), friendly YAML errors, ComfyUI timeouts /
progress / loud failures, and the VNCCS Step 2 loud failure.
All mocked — no ComfyUI or GPU needed.
"""

import io
import json
import urllib.error
from pathlib import Path
from unittest import mock

import pytest
import websocket
from typer.testing import CliRunner

from matcha.cli import app
from matcha.config import CharacterConfig, PoseOverride
from matcha.errors import GenerationError
from matcha.formatters.renpy import RenPyFormatter
from matcha.generators.comfyui import ComfyUIGenerator
from matcha import vnccs


# --- P0 #2: deploy-path bugs ---------------------------------------------

class TestSingleDimensionResize:
    def test_resize_width_only(self, tmp_path):
        from PIL import Image

        img_path = tmp_path / "s.png"
        Image.new("RGBA", (1024, 512)).save(img_path)
        RenPyFormatter(tmp_path).resize_for_renpy(img_path, max_width=512)
        assert Image.open(img_path).size == (512, 256)

    def test_resize_height_only(self, tmp_path):
        from PIL import Image

        img_path = tmp_path / "s.png"
        Image.new("RGBA", (512, 1024)).save(img_path)
        RenPyFormatter(tmp_path).resize_for_renpy(img_path, max_height=720)
        assert Image.open(img_path).size == (360, 720)

    def test_resize_no_bounds_is_noop(self, tmp_path):
        from PIL import Image

        img_path = tmp_path / "s.png"
        Image.new("RGBA", (512, 512)).save(img_path)
        RenPyFormatter(tmp_path).resize_for_renpy(img_path)
        assert Image.open(img_path).size == (512, 512)

    def test_format_batch_width_only_resizes(self, tmp_path):
        from PIL import Image

        img_path = tmp_path / "sakura_idle.png"
        Image.new("RGBA", (1024, 512)).save(img_path)
        RenPyFormatter(tmp_path).format_batch(
            [img_path], "sakura", ["idle"], max_width=512
        )
        assert Image.open(img_path).size == (512, 256)


class TestImagesSubdir:
    def test_script_paths_follow_subdir(self, tmp_path):
        f = RenPyFormatter(tmp_path, images_subdir="foo")
        block = f.script_block("sakura", ["idle", "happy"])
        assert 'image sakura idle = "images/foo/sakura_idle.png"' in block
        assert "images/characters/" not in block

    def test_layered_and_side_paths_follow_subdir(self, tmp_path):
        f = RenPyFormatter(tmp_path, images_subdir="foo")
        block = f.script_block(
            "sakura", ["idle"], layered=True, side_image=True
        )
        assert 'attribute idle default "images/foo/sakura_idle.png"' in block
        assert 'image side sakura idle = "images/foo/sakura_idle_side.png"' in block

    def test_default_subdir_is_characters(self, tmp_path):
        f = RenPyFormatter(tmp_path)
        block = f.script_block("sakura", ["idle"])
        assert 'image sakura idle = "images/characters/sakura_idle.png"' in block

    def test_empty_subdir_means_images_directly(self, tmp_path):
        f = RenPyFormatter(tmp_path, images_subdir="")
        block = f.script_block("sakura", ["idle"])
        assert 'image sakura idle = "images/sakura_idle.png"' in block

    def test_side_image_path_follows_subdir(self, tmp_path):
        f = RenPyFormatter(tmp_path, images_subdir="foo")
        assert f.side_image_path("sakura", "idle") == "images/foo/sakura_idle_side.png"


class TestEmptyPoses:
    def test_script_block_empty_poses_raises(self, tmp_path):
        with pytest.raises(ValueError, match="at least one pose"):
            RenPyFormatter(tmp_path).script_block("sakura", [])

    def test_config_empty_poses_rejected(self):
        with pytest.raises(Exception, match="poses"):
            CharacterConfig(name="s", description="d", poses=[])

    def test_config_missing_poses_rejected(self):
        with pytest.raises(Exception, match="poses"):
            CharacterConfig(name="s", description="d")

    def test_config_empty_name_rejected(self):
        with pytest.raises(Exception):
            CharacterConfig(name="", description="d", poses=["idle"])


# --- P0 #4: friendly YAML errors -----------------------------------------

class TestFriendlyYamlErrors:
    def test_malformed_yaml_no_traceback(self, tmp_path):
        cfg = tmp_path / "char.yaml"
        cfg.write_text("name: [unclosed\n  bad: : :\n")
        result = CliRunner().invoke(app, ["character", str(cfg), "--dry-run"])
        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert "YAML" in result.output

    def test_yaml_list_document_no_traceback(self, tmp_path):
        cfg = tmp_path / "char.yaml"
        cfg.write_text("- idle\n- happy\n")
        result = CliRunner().invoke(app, ["character", str(cfg), "--dry-run"])
        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert "mapping" in result.output

    def test_empty_yaml_no_traceback(self, tmp_path):
        cfg = tmp_path / "char.yaml"
        cfg.write_text("")
        result = CliRunner().invoke(app, ["character", str(cfg), "--dry-run"])
        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert "empty" in result.output

    def test_empty_poses_yaml_friendly_error(self, tmp_path):
        cfg = tmp_path / "char.yaml"
        cfg.write_text("name: s\ndescription: d\nposes: []\n")
        result = CliRunner().invoke(app, ["character", str(cfg), "--dry-run"])
        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert "poses" in result.output


# --- P0 #3/#4: ComfyUI timeouts, progress, loud failures ------------------

class TestComfyUITimeoutsAndErrors:
    def test_queue_prompt_http_error_is_generation_error(self):
        gen = ComfyUIGenerator("127.0.0.1:1")
        err = urllib.error.HTTPError(
            "http://x/prompt", 400, "Bad Request", hdrs=None,
            fp=io.BytesIO(b'{"error": "bad node"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(GenerationError, match="HTTP 400"):
                gen.queue_prompt({"1": {}})

    def test_queue_prompt_missing_prompt_id_is_generation_error(self):
        gen = ComfyUIGenerator("127.0.0.1:1")
        resp = mock.MagicMock()
        resp.read.return_value = b'{"foo": 1}'
        resp.__enter__.return_value = resp
        with mock.patch("urllib.request.urlopen", return_value=resp):
            with pytest.raises(GenerationError, match="no prompt_id"):
                gen.queue_prompt({"1": {}})

    def test_get_image_connection_drop_is_generation_error(self):
        gen = ComfyUIGenerator("127.0.0.1:1")
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("Connection reset"),
        ):
            with pytest.raises(GenerationError, match="download.*image"):
                gen.get_image("a.png", "", "output")

    def test_get_history_connection_drop_is_generation_error(self):
        gen = ComfyUIGenerator("127.0.0.1:1")
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=OSError("Connection reset"),
        ):
            with pytest.raises(GenerationError, match="history"):
                gen.get_history("p1")

    def test_wait_times_out_instead_of_hanging(self):
        gen = ComfyUIGenerator("127.0.0.1:9999")
        fake_ws = mock.MagicMock()
        fake_ws.recv.side_effect = websocket.WebSocketTimeoutException("timed out")
        with mock.patch("websocket.WebSocket", return_value=fake_ws):
            with pytest.raises(GenerationError, match="Timed out"):
                gen._wait_for_completion("p1", timeout=0.3)
        fake_ws.close.assert_called_once()

    def test_progress_frames_reach_callback(self):
        gen = ComfyUIGenerator("127.0.0.1:9999")
        frames = [
            json.dumps({"type": "progress", "data": {"value": 5, "max": 20, "node": "7", "prompt_id": "p1"}}),
            json.dumps({"type": "progress", "data": {"value": 20, "max": 20, "node": "7", "prompt_id": "p1"}}),
            json.dumps({"type": "executing", "data": {"node": None, "prompt_id": "p1"}}),
        ]
        seen = []
        fake_ws = mock.MagicMock()
        fake_ws.recv.side_effect = frames
        with mock.patch("websocket.WebSocket", return_value=fake_ws):
            gen._wait_for_completion("p1", on_progress=lambda v, m, n: seen.append((v, m, n)))
        assert seen == [(5, 20, "7"), (20, 20, "7")]


# --- P0 #1: VNCCS Step 2 loud failure -------------------------------------

def _vnccs_cfg():
    return CharacterConfig(
        name="s",
        description="1girl",
        poses=["idle"],
        pose_overrides={"idle": PoseOverride(outfit="red shirt")},
    )


class TestVnccsStep2LoudFailure:
    def test_step2_error_raises_not_silent_step1(self):
        gen = mock.MagicMock()
        gen.upload_image.return_value = "uploaded_pose.png"
        gen.generate_workflow.side_effect = [
            [b"step1"],
            GenerationError("clothes node failed"),
        ]
        with pytest.raises(GenerationError, match="Step 2.*clothes"):
            vnccs.generate_pose(gen, _vnccs_cfg(), "idle", seed=1, include_clothes=True)

    def test_step2_empty_output_raises(self):
        gen = mock.MagicMock()
        gen.upload_image.return_value = "uploaded_pose.png"
        gen.generate_workflow.side_effect = [[b"step1"], []]
        with pytest.raises(GenerationError, match="Step 2.*no images"):
            vnccs.generate_pose(gen, _vnccs_cfg(), "idle", seed=1, include_clothes=True)

    def test_step2_success_returns_clothed(self):
        gen = mock.MagicMock()
        gen.upload_image.return_value = "uploaded_pose.png"
        gen.generate_workflow.side_effect = [[b"step1"], [b"clothed"]]
        out = vnccs.generate_pose(gen, _vnccs_cfg(), "idle", seed=1, include_clothes=True)
        assert out == [b"clothed"]
        # Same uploaded pose plate feeds Step 1 and Step 2.
        assert gen.upload_image.call_count == 1
        step2_wf = gen.generate_workflow.call_args_list[1].args[0]
        assert step2_wf["728"]["inputs"]["image"] == "uploaded_pose.png"

    def test_step1_only_when_clothes_not_requested(self):
        gen = mock.MagicMock()
        gen.upload_image.return_value = "uploaded_pose.png"
        gen.generate_workflow.return_value = [b"step1"]
        out = vnccs.generate_pose(gen, _vnccs_cfg(), "idle", seed=1, include_clothes=False)
        assert out == [b"step1"]
        assert gen.generate_workflow.call_count == 1
