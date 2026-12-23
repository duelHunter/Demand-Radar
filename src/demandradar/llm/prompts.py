"""Load a lens's prompt files. The version is a hash of the text, so editing a prompt
automatically invalidates the extraction cache for it."""

from __future__ import annotations

import hashlib
from pathlib import Path


def load_prompt(lenses_dir: str | Path, lens: str, name: str) -> str:
    path = Path(lenses_dir) / lens / "prompts" / f"{name}.md"
    if not path.is_file():
        raise FileNotFoundError(f"prompt not found: {path}")
    return path.read_text(encoding="utf-8").strip()


def prompt_version(text: str) -> str:
    return "p-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
