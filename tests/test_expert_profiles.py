import struct
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from box.expert_profiles import ExpertProfiles, check_ranking


def test_export_save_rename_default_remove(tmp_path):
    profile = SimpleNamespace(id="qwen4-test", uses_strata=True, engine_config={"args": ["--expert-profile", "base"]})
    library = ExpertProfiles(tmp_path)
    worker = SimpleNamespace(profile=profile, process=SimpleNamespace(returncode=None),
                             expert_snapshot=None, expert_options=(None, False))
    scheduler = SimpleNamespace(gpu_workers=lambda: [worker])
    assert library.current(profile) == (None, False)
    library.change(profile, scheduler, {"action": "capture", "enabled": True})
    assert library.current(profile) == (None, True)
    with pytest.raises(HTTPException) as exc:
        library.change(profile, scheduler, {"action": "save", "name": "Coding"})
    assert exc.value.status_code == 409
    snapshot = library.snapshot_path()
    library.configure(profile, profile.engine_config, None, snapshot)
    raw = struct.pack("<4s5I4H", b"STRP", 1, 40, 256, 2, 2, 4, 20, 1, 50)
    snapshot.write_bytes(raw)
    worker.expert_snapshot = snapshot
    saved = library.change(profile, scheduler, {"action": "save", "name": "Coding"})["profiles"][0]
    key = saved["id"]
    assert library.export(profile.id, key).body == raw
    library.change(profile, scheduler, {"action": "rename", "id": key, "name": "Coding e SQL"})
    library.change(profile, scheduler, {"action": "default", "id": key})
    assert ExpertProfiles(tmp_path).current(profile) == (key, True)
    assert library.status(profile, scheduler)["profiles"][0]["name"] == "Coding e SQL"
    library.change(profile, scheduler, {"action": "remove", "id": key})
    assert library.current(profile) == (None, True)
    with pytest.raises(HTTPException):
        check_ranking(raw[:-1])
