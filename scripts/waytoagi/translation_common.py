"""Compatibility shim for the WaytoAGI translators.

The transport implementation lives in the reader skill's
`scripts/translation_common.py` (see PR #182). Import it by file path instead of
keeping a second byte-for-byte copy that would drift on every transport fix.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path


def _canonical_transport() -> Path:
    override = os.environ.get("WAYTOAGI_READER_DIR")
    here = Path(__file__).resolve()
    candidates = [
        Path(override) / "scripts" / "translation_common.py" if override else None,
        here.parent.parent / "translation_common.py",
        here.parents[2] / "media" / "waytoagi-reader" / "scripts" / "translation_common.py",
        Path("/opt/data/repos/agent-skills/media/waytoagi-reader/scripts/translation_common.py"),
    ]
    if override:
        candidates = candidates[:1] + candidates[2:]  # an explicit override must win
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate.resolve()
    raise RuntimeError("Cannot locate the shared WaytoAGI translation transport; "
                       "set WAYTOAGI_READER_DIR to the reader deployment root")


_SOURCE = _canonical_transport()
_SPEC = importlib.util.spec_from_file_location("_waytoagi_translation_transport", _SOURCE)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"Cannot load the shared translation transport at {_SOURCE}")
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)

post_translation = _MODULE.post_translation
