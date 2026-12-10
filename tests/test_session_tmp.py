"""Model sessions run in the system temp folder, never under the repository."""

import tempfile
from pathlib import Path

from zotwise.config import REPO_ROOT
from zotwise.session_tmp import session_tmp


def test_the_session_folder_is_in_the_system_temp_folder_and_outside_the_repository():
    # A data folder inside the repository, as with the default data_dir = "data".
    folder = session_tmp(REPO_ROOT / "data")
    assert folder.parent == Path(tempfile.gettempdir())
    assert REPO_ROOT.resolve() not in folder.resolve().parents


def test_two_data_folders_never_share_a_session_folder(tmp_path):
    assert session_tmp(tmp_path / "a") != session_tmp(tmp_path / "b")
    assert session_tmp(tmp_path / "a") == session_tmp(tmp_path / "a")
