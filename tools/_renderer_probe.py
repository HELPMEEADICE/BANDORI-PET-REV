"""Shared paths for renderer smoke tests with a disposable model cache."""
from pathlib import Path


def model_spec(root: Path, spec: str) -> str:
    """Resolve the archive file independently of its internal member name."""
    path, delimiter, member = spec.partition("::")
    return str((root / path).resolve()) + delimiter + member
