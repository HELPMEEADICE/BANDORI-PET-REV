"""Load the historical comparison code only in benchmark workers."""
from functools import cache
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import sys


@cache
def baseline_module(relative_path):
    root = os.environ.get("BANDORI_BASELINE_ROOT")
    if not root or not (path := Path(root) / relative_path).is_file():
        raise RuntimeError("Set BANDORI_BASELINE_ROOT to a checkout of 2812ac7. See tools/benchmarks/README.md")
    spec = spec_from_file_location(path.stem, path)
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module
