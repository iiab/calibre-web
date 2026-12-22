import os

from cps import config, file_helper


def test_del_temp_dir_removes_ram_dir_and_only_old_disk_exports(tmp_path, monkeypatch):
    ram_dir = tmp_path / "ram"
    ram_dir.mkdir()
    monkeypatch.setattr(file_helper, "get_temp_dir", lambda: str(ram_dir))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmpdir"))
    monkeypatch.setattr(config, "config_calibre_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(config, "config_port", 8083, raising=False)
    export_dir = file_helper.get_disk_temp_dir()
    old_export = os.path.join(export_dir, "old.epub")
    fresh_export = os.path.join(export_dir, "fresh.epub")
    with open(old_export, "wb") as f:
        f.write(b"old")
    with open(fresh_export, "wb") as f:
        f.write(b"fresh")
    os.utime(old_export, (0, 0))

    file_helper.del_temp_dir()

    assert not ram_dir.exists()
    assert not os.path.exists(old_export)
    assert os.path.exists(fresh_export)
