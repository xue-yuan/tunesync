"""Real gamdl path formatting (no network): the layouts the Settings presets offer."""

from pathlib import Path

import pytest
from gamdl.download import Tags
from pydantic import ValidationError

from tunesync.naming import ManagerPathFormatter
from tunesync.settings import Settings

TAGS = Tags(
    title="Never Gonna Give You Up",
    artist="Rick Astley",
    album="Whenever You Need Somebody",
    album_artist="Rick Astley",
    track_number=1,
    disc_number=1,
    disc_total=1,
)
FLAT = dict(
    album_folder_template="",
    compilation_folder_template="",
    no_album_folder_template="",
    single_disc_file_template="{artist} - {title}",
    multi_disc_file_template="{artist} - {title}",
    no_album_file_template="{artist} - {title}",
)


def path_for(tmp_path, **templates) -> Path:
    formatter = ManagerPathFormatter(tmp_path, **templates)
    return formatter.get_media_path(None, TAGS, extension=".m4a")


def test_default_layout_uses_album_folders(tmp_path):
    assert path_for(tmp_path) == tmp_path / "Rick Astley" / "Whenever You Need Somebody" / "01 Never Gonna Give You Up.m4a"


def test_flat_layout_puts_files_in_output_dir(tmp_path):
    assert path_for(tmp_path, **FLAT) == tmp_path / "Rick Astley - Never Gonna Give You Up.m4a"


def test_flat_layout_with_nested_file_template(tmp_path):
    templates = {**FLAT, "single_disc_file_template": "{artist}/{title}"}
    assert path_for(tmp_path, **templates) == tmp_path / "Rick Astley" / "Never Gonna Give You Up.m4a"


def test_values_cannot_escape_output_dir(tmp_path):
    evil = Tags(title="../../etc/passwd", artist="a/b", album=None)
    formatter = ManagerPathFormatter(tmp_path, **FLAT)
    path = formatter.get_media_path(None, evil, extension=".m4a")
    assert path.parent == tmp_path


@pytest.mark.parametrize(
    "changes",
    [
        {"album_folder_template": "a//b"},
        {"album_folder_template": "/abs"},
        {"single_disc_file_template": ""},
        {"single_disc_file_template": "dir/"},
    ],
)
def test_templates_gamdl_would_reject_fail_validation(changes):
    with pytest.raises(ValidationError):
        Settings(**changes)


def test_settings_accept_flat_preset():
    Settings(**FLAT)
