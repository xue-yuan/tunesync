"""Output path formatting on top of gamdl's PathFormatter.

gamdl 3.x treated an empty folder template as "no folder", which is how a
flat ``Artist - Title.m4a`` library was configured. gamdl 4.x rejects empty
path components outright, so that layout would fail every download. This
subclass restores the 3.x meaning for a *wholly* empty folder template only;
anything else still goes through gamdl's own validation and sanitising.
"""

from __future__ import annotations

from pathlib import Path

from gamdl.download import PathFormatter

_PLACEHOLDER = "__tunesync_flat__"


class ManagerPathFormatter(PathFormatter):
    def _path(self, folder_template, file_template, fields, extension) -> Path:
        if folder_template.strip():
            return super()._path(folder_template, file_template, fields, extension)
        # Format under a fixed placeholder folder, then lift the result out
        # of it, so file templates containing "/" keep working.
        nested = super()._path(_PLACEHOLDER, file_template, fields, extension)
        return self.output_dir.joinpath(nested.relative_to(self.output_dir / _PLACEHOLDER))


def template_error(template: str, *, folder: bool) -> str | None:
    """Why gamdl would reject this template at download time, if it would."""
    if folder and not template.strip():
        return None
    if not template.strip():
        return "must not be empty"
    if not all(part.strip() for part in template.split("/")):
        return "must not contain empty path parts (leading, trailing or double '/')"
    return None
