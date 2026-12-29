"""Offline prompt and Qt stream timings with extensions from a chosen checkout.

Run this script twice with --root pointing to the baseline and current trees.
Build both with the same interpreter and profile before sampling.
"""
import argparse
import json
from pathlib import Path
from statistics import median
import sys
from time import perf_counter_ns


def measure(operation, count: int) -> dict:
    for _ in range(3):
        operation()
    samples = []
    for _ in range(count):
        start = perf_counter_ns()
        operation()
        samples.append((perf_counter_ns() - start) / 1e6)
    return {
        "median_ms": median(samples),
        "p95_ms": sorted(samples)[(95 * count - 1) // 100],
        "samples_ms": samples,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--samples", type=int, default=31)
    options = parser.parse_args()
    if options.samples < 1:
        parser.error("--samples must be positive")
    root = options.root.resolve()
    sys.path.insert(0, str(root))

    from bandori_core import _pet_llm
    from bandori_llm.llm_manager import LLMStreamWorker, _get_character_md_prompt
    from bandori_llm.token_usage import estimate_text_tokens
    from tools.benchmark_llm_backend import wire

    extension = Path(_pet_llm.__file__).resolve()
    if not extension.is_relative_to(root):
        raise RuntimeError(f"Wrong native extension for {root}: {extension}")
    small = wire(4096, 1)
    batch = [("猫" * 32, "")]
    mixed = "Hello, 世界! 🐈️ いろは. A_B 01234?\n" * 4096

    def persona():
        if not _get_character_md_prompt("kasumi"):
            raise RuntimeError("Missing kasumi character profile")

    def fragmented():
        worker = LLMStreamWorker("https://example.org", "", "fixture", [])
        for _ in range(8192):
            worker._apply_batch(batch)
        assert len(worker._full_text) == 8192 * 32

    def replay(step):
        decoder = _pet_llm.Replay()
        worker = LLMStreamWorker("https://example.org", "", "fixture", [])
        for pos in range(0, len(small), step):
            deltas, _ = decoder.feed(small[pos:pos + step], False)
            worker._apply_batch(deltas)
        decoder.feed(b"", True)
        assert len(worker._full_text) == 4096

    result = {
        "python": sys.version,
        "extension": str(extension),
        "samples": options.samples,
        "persona": measure(persona, options.samples),
        "fragmented": measure(fragmented, options.samples),
        "replay_4096": measure(lambda: replay(4096), options.samples),
        "replay_37": measure(lambda: replay(37), options.samples),
        "estimate": measure(lambda: estimate_text_tokens(mixed), options.samples),
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
