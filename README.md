# PulseLoop

**One agent makes the change. A separate reviewer checks it. You decide what ships.**

PulseLoop is a Python engine for repeatable agent workflows. Describe a task, choose the steps and checks, then inspect the evidence before accepting the result. Use it from the terminal or through MCP.

[中文说明](README.zh-CN.md) · [Interactive demo](https://loongzb01.github.io/PulseLoop/) · [Architecture](ARCHITECTURE.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

## Try it without a model key

Use Git and Python 3.12 on macOS or Linux. Run these commands from a terminal.

```bash
git clone https://github.com/loongzb01/PulseLoop.git
cd PulseLoop
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
pulseloop demo evals/fixtures/coding_loop --speed 0
```

This replays 27 recorded events, including a human decision. No provider is called and no code is published. Look for `"status": "success"` in the final JSON. Remove `--speed 0` for timed playback.

## What happens when tests pass but the change is wrong?

In a historical data task, two records had the same trading date but different publication times. The first patch passed the existing checks. A separate reviewer found a case where a historical query returned a record too early. The agent received that counterexample, revised the code and passed both checks before human approval.

```mermaid
flowchart LR
  A[Implement] --> B[Check]
  B -->|Pass| C[Independent review]
  B -->|Fail| A
  C -->|Specific feedback| A
  C -->|Pass| D[Human approval]
  D -->|Approve| E[Accept]
```

The [browser demo](https://loongzb01.github.io/PulseLoop/) walks through an abbreviated, anonymized trace and a separate input-restoration experiment. Its JavaScript model illustrates the decisions. The engine lives in [src/pulseloop](src/pulseloop).

## Build a workflow

Register the MCP server with your client using the absolute path to the installed `pulseloop` executable and the argument `mcp`. For example, from this checkout with Claude Code installed:

```bash
claude mcp add --scope user pulseloop -- "$PWD/.venv/bin/pulseloop" mcp
```

Ask the client to design a workflow in a disposable repository. Review the permissions and model choices before confirming.

> Create a PulseLoop named calc_power. Add a power function to calc.py, using only calc.py and test_calc.py. Verify it with python3 -m unittest. Return failed checks to the implementer at most twice. Ask for my approval before publishing to main. Show me the plan first.

Interactive creation uses two confirmations. First review the proposed steps. PulseLoop compiles the graph, the model fills in parameters, and the engine validates the result. Review the readback before saving. The `recompile` command rebuilds a saved definition from its design record.

## Run and inspect

Run against a trusted Git repository with at least one commit. The example assumes the workflow above is saved and your chosen backend is configured.

```bash
pulseloop loops
pulseloop run --loop calc_power --repo . --wait
```

Use `pulseloop tui` for the terminal UI. At the entry screen, Ctrl+Q exits.

- **Authoring** — specify a bounded retry path, permissions and acceptance criteria.
- **Execution** — choose a CLI backend such as Codex, Claude Code, Kimi or commandcode. Adapter availability depends on installed tools and provider accounts. See the [backend matrix](docs/architecture/layers/runtime.md).
- **Verification** — use programmatic checks, read-only reviews and human gates. A failed round cannot become the next baseline.
- **Recovery** — inspect recorded events, resolve pauses and resume interrupted work. Approval and publication are separate decisions.

## Scope

Alpha software. Only run trusted workflows. The engine can launch commands, use external services and modify a Git worktree. A worktree is not an OS sandbox. Live model calls may incur costs. See [local state](docs/local.md) before sharing any run artifacts.

For a deeper tour see the [design guide](docs/design/pulseloop-v2-direction.md), [JSON contracts](contracts), and [offline fixtures](evals/fixtures). Run the [offline checks](CONTRIBUTING.md) before submitting a change.

Licensed under [Apache-2.0](LICENSE).
