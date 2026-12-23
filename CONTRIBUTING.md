# Contributing

Start with a small, reproducible example. For a fix, add an offline test that fails on the prior behavior. Include the expected behavior, a short explanation of the change and the commands you ran. Do not include real credentials, worktrees or captured model sessions.

## Development

Use a source checkout, Git, Node.js 22+ for the optional website tests, and Python 3.12 on macOS or Linux.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest -q -m 'not external' tests/kernel
python tools/gen_types.py --check
python tools/refresh_fixture_ids.py --check
python tools/check_layers.py
python evals/run_eval.py --model fake
node --test web-test/loop.test.js
```

Run tests for the affected layers individually. For a parallel run use `-n 4 --dist loadgroup`. Use `git diff --check` before submitting. Public CI never needs access to a model account. Live backend tests are opt-in and may consume credits.

## Project map

- `contracts/` defines the JSON schemas. Regenerate Python types with `python tools/gen_types.py`.
- `src/pulseloop/kernel/` reduces events into state and makes scheduling decisions.
- `runtime/` executes tools and processes. `services/` coordinates runs and recovery.
- `authoring/` compiles workflow definitions. `interfaces/` exposes CLI, TUI and MCP.
- After editing `.agent/commands.yaml`, copy it to `src/pulseloop/authoring/commands.yaml` for wheel installs. A test checks parity.
- `docs/` holds the static project site and developer notes. `web-test/` tests the browser demo using Node's built-in runner.

The [architecture rules](ARCHITECTURE.md) and layer notes are primarily in Chinese. Historical references in these files identify design decisions and regression cases. Private development reports are excluded from the distribution.
