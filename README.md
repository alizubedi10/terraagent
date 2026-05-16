# TerraAgent

**An open-source AI agent that reads your Terraform like a senior engineer would: catches its own mistakes, plans the fixes, and ships clean IaC.**

TerraAgent runs a continuous agentic loop over your Terraform codebase — analyzing your `.tf` files, simulating `terraform plan`, applying targeted fixes, and re-validating — until the code is clean. No manual intervention required.

```bash
terraagent scan ./infra/
terraagent scan main.tf --show-diff
terraagent scan main.tf --output fixed.tf
```

---

## Why this exists

IaC engineers spend a disproportionate amount of time on mechanical, repetitive work: tracking down undefined variable references, hardening security groups, adding missing encryption flags, pinning provider versions, and wiring up backend configuration. These are exactly the kinds of tasks an LLM agent is well-suited for — they require broad Terraform knowledge, pattern matching across a codebase, and iterative refinement until the output is clean.

TerraAgent is an experiment in applying agentic AI to that workflow. It is not a linter (linters have fixed rules and no ability to reason about context), and it is not a code generator (it works on your existing code, not a blank slate). It is closer to a pair programmer that runs autonomously until the code passes validation.

---

## How it works

The agent uses Claude's tool-use API to orchestrate a multi-step reasoning loop. At each iteration, Claude decides which tool to call next based on its full conversation history — all prior analyses, plan output, and applied fixes are in context. This means later iterations build on earlier ones rather than starting fresh.

```
.tf files  →  [analyze structure]  →  [check provider docs]
              [simulate plan]      →  [apply fix]  →  [validate]
                                            ↑
                                     loops back if errors remain
```

The agent terminates when it calls `validate_and_complete`, signaling it is satisfied with the corrected code. A safety ceiling of 10 iterations prevents runaway loops.

When `terraform` is installed locally, the `run_terraform_plan` tool executes a real `terraform validate` via subprocess and feeds the actual output back to the agent. When it is not installed, a focused Claude call simulates the plan output with equivalent fidelity for syntax and reference errors.

---

## What the agent corrects

Given the sample file in `examples/sample_with_issues.tf`, a typical agent session produces corrections in three to five iterations:

**Structural fixes** — declares a missing `variable "aws_region"` block, adds a `required_version` constraint to the `terraform` block, and adds a backend configuration stub.

**Provider fixes** — adds version constraints to all entries in the `required_providers` block so CI runs don't silently pull in breaking provider versions.

**Security fixes** — restricts SSH ingress from `0.0.0.0/0` to a private CIDR range, sets `map_public_ip_on_launch = false` on subnets, enables EBS encryption, and adds IMDSv2 enforcement on EC2 instances.

**Tagging** — adds `Environment` and `Owner` tags to all resources via the provider's `default_tags` block.

---

## Installation

```bash
# Clone the repo
git clone https://github.com/YOUR_HANDLE/terraagent
cd terraagent

# Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install the package
pip install -e .

# Set your Anthropic API key
export ANTHROPIC_API_KEY=sk-ant-...
```

Requires Python 3.10+. Terraform installation is optional — the agent falls back to AI-simulated plan output if `terraform` is not in PATH.

---

## Usage

```bash
# Scan a single file
terraagent scan main.tf

# Scan an entire directory
terraagent scan ./infra/

# Preview corrections without writing to disk
terraagent scan main.tf --dry-run --show-diff

# Write to a specific output file
terraagent scan main.tf --output fixed.tf

# Show corrected code in terminal after completion
terraagent scan main.tf --show-diff

# Verbose mode — shows agent reasoning at each step
terraagent scan main.tf --verbose
```

---

## Project structure

```
terraagent/
├── terraagent/
│   ├── __init__.py       # Package version
│   ├── agent.py          # Agentic loop — message history, iteration control, Rich output
│   ├── tools.py          # Tool definitions (Claude schema) + executors (Python logic)
│   └── cli.py            # Click CLI with scan command
├── examples/
│   └── sample_with_issues.tf   # Demo file with intentional errors
├── pyproject.toml
└── requirements.txt
```

---

## Design decisions

**Why a separate executor for each tool?** The `ToolExecutor` class makes focused, single-purpose Claude API calls for each tool action. The main agent loop handles strategy (which tool to call, in what order, when to stop), while the executors handle execution (the actual analysis, plan simulation, and code generation). Mixing them in a single call would produce longer, less reliable outputs.

**Why a mutable code reference instead of passing code through messages?** When `apply_fix` updates the code, subsequent tool calls need the latest version immediately — not the version the agent had in its context two iterations ago. The `code_holder` list acts as a shared mutable reference that the executor updates in place and every subsequent dispatch reads from, preventing stale-code bugs.

**Why keep the dispatch loop explicit?** The Anthropic SDK's automatic tool dispatch is convenient but opaque. Keeping the loop explicit — iterating over `tool_use` blocks, calling `executor.dispatch`, building `tool_result` messages manually — makes it straightforward to add logging, retries, or alternative models to individual steps without restructuring the whole system.

---

## Limitations

The `apply_fix` tool generates the entire corrected file in a single call. For very large Terraform codebases (5,000+ lines across many modules), this hits context limits and produces unreliable output. A future version should operate on individual resource blocks rather than the full concatenated file.

The agent currently targets AWS resources. Azure (AzureRM) and GCP (Google provider) support is planned.

---

## Roadmap

- [ ] Module-level diffing so `apply_fix` operates on individual resource blocks
- [ ] Azure and GCP provider support
- [ ] VS Code extension that surfaces violations inline as you type
- [ ] GitHub Actions integration for PR-time checking
- [ ] Structured JSON output mode for CI pipeline integration

---

## Contributing

Issues and PRs are welcome. If you have deep Terraform or cloud infrastructure experience and want to improve the tool definitions or add provider-specific knowledge, that is the highest-leverage contribution this project needs.

---

## License

MIT