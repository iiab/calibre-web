from cps import constants, file_helper


def test_del_temp_dir_removes_ram_and_disk_temp_dirs(tmp_path, monkeypatch):
    ram_dir = tmp_path / "ram"
    disk_dir = tmp_path / "config" / "metadata_export_tmp"
    ram_dir.mkdir()
    disk_dir.mkdir(parents=True)
    monkeypatch.setattr(file_helper, "get_temp_dir", lambda: str(ram_dir))
    monkeypatch.setattr(constants, "CONFIG_DIR", str(tmp_path / "config"))

    file_helper.del_temp_dir()

    assert not ram_dir.exists()
    assert not disk_dir.exists()
