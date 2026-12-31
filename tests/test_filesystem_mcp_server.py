import subprocess
import sys
import unittest
from pathlib import Path

import filesystem_mcp_server


class ReadTextFileTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_small_file_is_returned_verbatim(self):
        target = self.root / "small.txt"
        target.write_text("香澄的日记\nsecond line", encoding="utf-8")

        self.assertEqual(
            "香澄的日记\nsecond line",
            filesystem_mcp_server._read_text_file(target, max_chars=20_000),
        )

    def test_long_file_is_truncated_with_notice(self):
        target = self.root / "long.txt"
        target.write_text("a" * 5_000, encoding="utf-8")

        result = filesystem_mcp_server._read_text_file(target, max_chars=1_000)

        self.assertTrue(result.startswith("a" * 1_000))
        self.assertIn("[truncated to 1000 characters]", result)

    def test_file_exactly_at_limit_has_no_truncation_notice(self):
        target = self.root / "exact.txt"
        target.write_text("b" * 1_000, encoding="utf-8")

        result = filesystem_mcp_server._read_text_file(target, max_chars=1_000)

        self.assertEqual("b" * 1_000, result)

    def test_huge_file_does_not_load_fully_into_memory(self):
        target = self.root / "huge.log"
        chunk = b"x" * (1 << 20)
        with target.open("wb") as handle:
            for _ in range(200):
                handle.write(chunk)

        # Measure the reader, not the Python test process. Peak RSS must include
        # transient allocations even if they have been freed before the reply.
        if sys.platform == "win32":
            import psutil
            from bandori_tools.agent_cli import program
            from bandori_tools.mcp_bridge import StdioMcpClient

            binary = program("filesystem-mcp-server")
            owner = psutil.Process()
            before = set(owner.children())
            with StdioMcpClient(dict(command=str(binary), args=[str(self.root)])) as client:
                readers = [p for p in set(owner.children()) - before if Path(p.exe()).samefile(binary)]
                self.assertEqual(len(readers), 1)
                result = client.call_tool("read_text_file", {"path": target.name, "max_chars": 100_000})
                peak = readers[0].memory_info().peak_wset
        else:
            # A fresh parent gives RUSAGE_CHILDREN a clean high-water mark.
            probe = (
                "import resource, sys, filesystem_mcp_server as fs\n"
                "print(fs._read_text_file(sys.argv[1], 100000))\n"
                "print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)\n"
            )
            output = subprocess.check_output(
                [sys.executable, "-c", probe, str(target)],
                cwd=Path(filesystem_mcp_server.__file__).parent,
                timeout=20,
                encoding="utf-8",
            )
            result, rss = output.rstrip().rsplit("\n", 1)
            peak = int(rss) * (1 if sys.platform == "darwin" else 1024)
        self.assertTrue(result.startswith("x" * 100_000))
        self.assertIn("[truncated to 100000 characters]", result)
        self.assertGreater(peak, 0)
        self.assertLess(peak, 100 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
