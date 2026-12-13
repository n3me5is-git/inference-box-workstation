import json
import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

from box.config import Configuration


SOURCE = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh")


def test_legacy_profile_location_is_discovered(tmp_path):
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    legacy = profile_dir / "previous-profile-name.json"
    legacy.write_text("[]", encoding="utf-8")
    assert Configuration(tmp_path, None, None).profile_path == legacy
    preferred = profile_dir / "workstation.json"
    preferred.write_text("[]", encoding="utf-8")
    assert Configuration(tmp_path, None, None).profile_path == preferred


def test_installation_catalog_covers_bundled_models():
    catalog = json.loads((SOURCE / "deploy/pascal-catalog.json").read_text(encoding="utf-8"))
    profiles = json.loads((SOURCE / "profiles/workstation.json").read_text(encoding="utf-8-sig"))
    assert set(catalog["models"]) == {profile["id"] for profile in profiles}
    for recipe in catalog["models"].values():
        assert set(recipe["engines"]) <= set(catalog["engines"])
        assert set(recipe["bundles"]) <= set(catalog["bundles"])
        assert recipe["bundles"] or recipe.get("script") or recipe.get("downloads") or recipe.get("manual")
        for resource in recipe.get("resources", ()):
            binary = (SOURCE / "resources" / resource["file"]).read_bytes()
            assert hashlib.sha256(binary).hexdigest() == resource["sha256"]


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is required for workstation plans")
def test_install_and_update_plans_leave_disks_unchanged(tmp_path):
    root = tmp_path / "Inference Box"
    data = tmp_path / "Inference Box Data"
    fast = tmp_path / "Fast SSD"
    script = SOURCE / "deploy/Manage-InferenceBox.ps1"

    def plan(options):
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
             f"$ErrorActionPreference='Stop'; & '{script}' -Root '{root}' -DataRoot '{data}' "
             f"-FastRoot '{fast}' {options} -Plan | ConvertTo-Json -Depth 10 -Compress"],
            check=True, capture_output=True, encoding="utf-8", timeout=30,
        )
        return json.loads(result.stdout)

    fresh = plan("-Mode Install -Release v0.1.0-preview.56 -Models bonsai-9b,embeddinggemma-2,qwen4-unsloth -Components cloudflared")
    assert fresh["engines"] == ["cloudflared", "ffmpeg", "prism", "strata"]
    assert fresh["manual"] == []
    assert fresh["local_conversion"] == ["qwen4-unsloth"]
    assert fresh["fast_root"] == str(fast)
    assert list(tmp_path.iterdir()) == []

    data_home = data / "Orchestrator Server"
    data_home.mkdir(parents=True)
    selection = data_home / "managed-install.json"
    original = json.dumps({
        "root": str(root), "fast_root": str(fast), "release": "v0.1.0-preview.56",
        "models": ["bonsai-9b", "embeddinggemma-2"], "components": ["cloudflared"],
    })
    selection.write_text(original, encoding="utf-8")
    update = plan("-Mode Update -Models parakeet-v3 -DisableModels embeddinggemma-2")
    assert update["release"] == "v0.1.0-preview.56"
    assert update["models"] == ["bonsai-9b", "parakeet-v3"]
    assert update["engines"] == ["cloudflared", "nemo", "prism"]
    assert selection.read_text(encoding="utf-8") == original
    assert not root.exists() and not fast.exists()


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is required for workstation plans")
def test_wizard_installs_with_pascal_defaults_and_previews_uninstall(tmp_path):
    root = tmp_path / "wizard"
    script = SOURCE / "deploy/Setup-InferenceBox.ps1"

    def run(options):
        response = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
             f"$ErrorActionPreference='Stop'; & '{script}' -Root '{root}' {options} -Plan | ConvertTo-Json -Compress"],
            check=True, capture_output=True, encoding="utf-8", timeout=30,
        )
        return json.loads(response.stdout)

    install = run("-Action Install -SelectedModels whisperx-large-v3,parakeet-v3")
    assert install["settings_defaults"]["idle_seconds"] == 600
    assert install["settings_defaults"]["gpu_resident_limit"] == 2
    assert not root.exists()
    home = root / "Orchestrator Server"
    home.mkdir(parents=True)
    (home / "managed-install.json").write_text(json.dumps({"root": str(root), "fast_root": str(root)}))
    uninstall = run("-Action Remove")
    assert Path(uninstall["files"][0]) == home / "InferenceBox/InferenceBox.exe"
    assert "Models" in uninstall["preserved"]
    assert (home / "managed-install.json").is_file()
