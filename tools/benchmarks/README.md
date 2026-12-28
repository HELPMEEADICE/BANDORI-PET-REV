# Historical database and IPC comparisons

The Rust benchmarks compare against the Python implementations at commit `2812ac7`.
Only the benchmark workers need the historical files. From the repository root,
create a separate checkout and point the workers at it.

```powershell
git worktree add --detach ../bandori-baseline 2812ac7
$env:BANDORI_BASELINE_ROOT = (Resolve-Path ../bandori-baseline).Path
```

On Linux and macOS use `export BANDORI_BASELINE_ROOT="$(cd ../bandori-baseline && pwd)"`
after the same Git command. Build the current extensions as described in the
[project README](../../README.md), then run the desired comparison.

```sh
python tools/benchmarks/database_benchmark.py --output database-results.json
python tools/benchmarks/ipc_benchmark.py --output ipc-results.json
```

The ordinary test suite uses reference data in `tests/baselines` and requires no historical checkout.
