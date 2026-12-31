"""Offline persona previews use the runtime's Rust catalog and bounded file cache."""
from functools import lru_cache
from pathlib import Path

from bandori_core import _pet_llm
from bandori_core.process_utils import app_base_dir


_BASE_DIR = app_base_dir()


@lru_cache(maxsize=2)
def _store(root: Path):
    return _pet_llm.PromptStore(root)


def character_markdown(character: str) -> str:
    return _store(_BASE_DIR).markdown(character)


def default_character_persona_prompt(character: str, config_manager=None) -> str:
    return _store(_BASE_DIR).default_persona(character)
