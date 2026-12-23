"""askr ide install / reload: copy the extension, then tell every window to reload."""
import json
import os
import time
from unittest.mock import patch

import pytest

from askr.cli import askr as cli


def test_reload_writes_a_fresh_stamp(tmp_path):
    with patch.object(cli, "IDE_RELOAD_PATH", str(tmp_path / "ide_reload.json")):
        before = time.time()
        cli.cmd_ide(["reload"])
        assert json.load(open(tmp_path / "ide_reload.json"))["ts"] >= before


def test_install_copies_then_stamps(tmp_path):
    with patch.object(cli, "IDE_RELOAD_PATH", str(tmp_path / "ide_reload.json")), \
         patch.object(cli, "_install_ide_extension", return_value=[str(tmp_path)]) as inst:
        cli.cmd_ide(["install"])
    inst.assert_called_once()
    assert os.path.exists(tmp_path / "ide_reload.json")


def test_install_with_no_editor_exits_without_stamping(tmp_path):
    with patch.object(cli, "IDE_RELOAD_PATH", str(tmp_path / "ide_reload.json")), \
         patch.object(cli, "_install_ide_extension", return_value=[]):
        with pytest.raises(SystemExit):
            cli.cmd_ide(["install"])
    assert not os.path.exists(tmp_path / "ide_reload.json")


def test_unknown_subcommand_does_nothing(tmp_path):
    with patch.object(cli, "IDE_RELOAD_PATH", str(tmp_path / "ide_reload.json")):
        cli.cmd_ide([])
    assert not os.path.exists(tmp_path / "ide_reload.json")
