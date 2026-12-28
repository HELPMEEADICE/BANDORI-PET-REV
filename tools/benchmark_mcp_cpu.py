"""Compare equal call counts, idle resources and independent server fan-out."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import time

from benchmark_mcp import BASE, ROOT, SELF, STDIO, load_bridge, measure, sample, validated


def trial(baseline):
    bridge = load_bridge(baseline)
    data = {"start": sample(), "client": {}, "server_cpu_s": {}}
    payload = "x" * 1024
    with bridge.StdioMcpClient(STDIO) as client:
        def call():
            validated(client.call_tool("echo", {"data": payload}), payload)

        child, = SELF.children()
        for level in (1, 5, 20, 50, 100):
            key = str(level)
            start = sample(child)["cpu_s"]
            measure(data["client"], key, call, count=10000, size=1024, workers=level)
            data["server_cpu_s"][key] = sample(child)["cpu_s"] - start
            data["client"][key]["snapshot"] = sample()
    bridge.close_mcp_clients()
    data["closed"] = sample()
    time.sleep(12)
    data["idle"] = sample()
    assert not data["idle"]["children"]
    with ExitStack() as stack:
        for i in range(1, 21):
            client = stack.enter_context(bridge.StdioMcpClient(STDIO))
            validated(client.call_tool("echo", {"data": payload}), payload)
            if i in (1, 5, 20):
                data[f"servers_{i}"] = sample()
                assert data[f"servers_{i}"]["children"] == i
    data["servers_closed"] = sample()
    assert not data["servers_closed"]["children"]
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = {"baseline": BASE, "sha": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()}
    for backend in ("python", "rust"):
        # Use separate interpreters so cached libraries and high water marks are independent.
        result = subprocess.run([sys.executable, __file__, "--child", backend], capture_output=True,
                                text=True, timeout=180, check=True)
        data[backend] = json.loads(result.stdout)
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        with ThreadPoolExecutor(max_workers=1) as pool:
            print(json.dumps(pool.submit(trial, sys.argv[2] == "python").result()))
    else:
        main()
