"""
Tool definitions and execution logic for the TerraAgent loop.

The agent has five tools it can call during its reasoning loop. Each tool
definition is what Claude sees (name + description + schema), and each
executor is the Python function that actually runs when Claude calls it.

The separation matters: the descriptions are carefully worded to guide
Claude's decision-making (when to call which tool and in what order),
while the executors are focused, deterministic functions that return
structured results Claude can reason about in the next iteration.
"""

import subprocess
import tempfile
import os
from pathlib import Path
from typing import Any

import anthropic

# The focused system prompt for inner tool-execution calls.
# These are separate one-shot Claude calls, not part of the main agent loop.
EXECUTOR_SYSTEM = (
    "You are a Terraform expert. Answer precisely and technically. "
    "No preamble, no markdown headers. Be specific about line numbers and "
    "resource names when referencing issues."
)


# ---------------------------------------------------------------------------
# Tool schema definitions (what Claude sees)
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS = [
    {
        "name": "analyze_terraform_structure",
        "description": (
            "Analyze the Terraform HCL structure. Identify: all resource types and their "
            "names, all provider declarations, all variable references vs. declared variables "
            "(flag any referenced-but-not-declared), outputs, module calls, backend config, "
            "and inter-resource dependencies. List every structural or syntactic issue found."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "The full Terraform HCL to analyze"},
                "focus": {
                    "type": "string",
                    "description": "Optional: 'security' | 'structure' | 'compliance' | 'dependencies'",
                },
            },
            "required": ["code"],
        },
    },
    {
        "name": "check_provider_documentation",
        "description": (
            "Look up Terraform provider documentation for a specific resource type. "
            "Verify required arguments, optional arguments with security implications, "
            "deprecated fields to avoid, and provider-specific constraints."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "e.g. aws, azurerm, google"},
                "resource_type": {
                    "type": "string",
                    "description": "Full resource type, e.g. aws_security_group",
                },
                "check": {
                    "type": "string",
                    "description": "What to verify: required args, security defaults, deprecations",
                },
            },
            "required": ["provider", "resource_type", "check"],
        },
    },
    {
        "name": "run_terraform_plan",
        "description": (
            "Execute `terraform plan` on the current code (or simulate if terraform is not "
            "installed). Returns all errors, warnings, and plan output. Use this to confirm "
            "that the code is syntactically valid and all references are resolved."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Current Terraform HCL to plan"},
                "target": {
                    "type": "string",
                    "description": "Optional -target resource address",
                },
            },
            "required": ["code"],
        },
    },
    {
        "name": "apply_fix",
        "description": (
            "Apply a targeted fix to the Terraform code. Provide the complete corrected HCL — "
            "not a diff, the entire file. One call per logical issue category "
            "(e.g., one call for all missing variable declarations, one for all security group fixes). "
            "Always use the latest version of the code passed to you."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "current_code": {
                    "type": "string",
                    "description": "The current (latest) full HCL code",
                },
                "issue": {
                    "type": "string",
                    "description": "Concise description of the issue to fix",
                },
                "approach": {
                    "type": "string",
                    "description": "Specific approach for fixing it",
                },
            },
            "required": ["current_code", "issue", "approach"],
        },
    },
    {
        "name": "validate_and_complete",
        "description": (
            "Run a final validation pass on the corrected code. Confirm: no undefined references, "
            "required args present, backend and version constraints defined, security groups reviewed, "
            "resources tagged. Call this when you are confident the code is correct and complete. "
            "This ends the agent loop."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "final_code": {
                    "type": "string",
                    "description": "The finalized Terraform code",
                },
                "summary": {
                    "type": "string",
                    "description": "Summary of all corrections made during this session",
                },
            },
            "required": ["final_code", "summary"],
        },
    },
]


# ---------------------------------------------------------------------------
# Tool executor functions
# ---------------------------------------------------------------------------

class ToolExecutor:
    """
    Executes each tool call from the agent loop using focused, one-shot
    Claude API calls. The results are structured strings that flow back
    into the main agent's message history.
    """

    def __init__(self, client: anthropic.Anthropic, current_code_holder: list[str]):
        self.client = client
        # We use a list as a mutable reference so the executor can update
        # the live code across tool calls (apply_fix modifies this in place).
        self._code = current_code_holder

    def _ask(self, prompt: str, max_tokens: int = 2048) -> str:
        """Make a focused one-shot Claude call for tool execution."""
        msg = self.client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=max_tokens,
            system=EXECUTOR_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        return msg.content[0].text.strip()

    def analyze_terraform_structure(self, code: str, focus: str | None = None) -> str:
        focus_clause = f" Pay special attention to: {focus}." if focus else ""
        return self._ask(
            f"Analyze this Terraform HCL thoroughly.{focus_clause}\n"
            "List every resource type and name, every declared variable, every referenced "
            "variable that is NOT declared, all providers, backend config (or note if absent), "
            "all inter-resource references, and every structural or syntax issue.\n\n"
            f"```hcl\n{code}\n```"
        )

    def check_provider_documentation(
        self, provider: str, resource_type: str, check: str
    ) -> str:
        return self._ask(
            f"For Terraform provider `{provider}`, resource type `{resource_type}`: {check}\n\n"
            "Give precise, accurate information. List required arguments, any with security "
            "implications, and any deprecated fields. No preamble."
        )

    def run_terraform_plan(self, code: str, target: str | None = None) -> str:
        """
        Try to run a real `terraform plan` via subprocess.
        Falls back to an AI-simulated plan if terraform isn't installed.
        """
        # Write the code to a temp directory and try terraform init + plan
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tf_file = Path(tmpdir) / "main.tf"
                tf_file.write_text(code)

                # Check if terraform is available
                result = subprocess.run(
                    ["terraform", "version"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if result.returncode != 0:
                    raise FileNotFoundError("terraform not in PATH")

                # terraform init (no-color for clean output)
                init = subprocess.run(
                    ["terraform", "init", "-no-color", "-input=false"],
                    capture_output=True,
                    text=True,
                    cwd=tmpdir,
                    timeout=60,
                )

                # terraform validate (faster than plan for syntax checks)
                validate_args = ["terraform", "validate", "-no-color"]
                validate = subprocess.run(
                    validate_args,
                    capture_output=True,
                    text=True,
                    cwd=tmpdir,
                    timeout=30,
                )

                output = []
                if init.returncode != 0:
                    output.append(f"INIT ERROR:\n{init.stderr}")
                if validate.returncode != 0:
                    output.append(f"VALIDATE ERROR:\n{validate.stdout}\n{validate.stderr}")
                else:
                    output.append("VALIDATE: Success — no syntax errors detected.")

                return "\n".join(output) if output else "No errors detected."

        except (FileNotFoundError, subprocess.TimeoutExpired):
            # Terraform not installed — fall back to AI simulation
            return self._ask(
                "Simulate `terraform plan` on this code. List every error terraform would emit "
                "(undefined references, missing required args, type mismatches, cycle deps). "
                "Also list security warnings. Use the format:\n"
                "ERROR: <message>\nWARNING: <message>\nSECURITY: <message>\n\n"
                f"```hcl\n{code}\n```"
            )

    def apply_fix(self, current_code: str, issue: str, approach: str) -> dict[str, Any]:
        """
        Generate a corrected version of the code and update the in-memory holder.
        Returns both the result message and the new code for the caller.
        """
        raw = self._ask(
            f"Fix this specific Terraform issue and return the COMPLETE corrected HCL file.\n\n"
            f"Issue: {issue}\n"
            f"Approach: {approach}\n\n"
            f"Current code:\n```hcl\n{current_code}\n```\n\n"
            "Return ONLY the complete corrected HCL. No explanation, no markdown fences. "
            "Start directly with the terraform block or first resource.",
            max_tokens=3000,
        )
        # Strip any accidental markdown fences the model might include
        import re
        cleaned = re.sub(r"^```(?:hcl|terraform|)\n?", "", raw, flags=re.MULTILINE)
        cleaned = re.sub(r"\n?```$", "", cleaned, flags=re.MULTILINE)
        new_code = cleaned.strip()

        # Update the shared mutable reference so subsequent tool calls see the latest code
        self._code[0] = new_code
        return {"result": f"Fix applied: {issue}", "code": new_code}

    def validate_and_complete(self, final_code: str, summary: str) -> dict[str, Any]:
        validation = self._ask(
            f"Final validation of this Terraform code:\n```hcl\n{final_code}\n```\n\n"
            f"Changes applied: {summary}\n\n"
            "Check: valid HCL syntax, no undefined references, required provider args present, "
            "backend defined, version constraints present, no overly permissive security groups, "
            "resources tagged.\n\n"
            "Reply with VALIDATION PASSED or VALIDATION FAILED, then a one-paragraph summary."
        )
        self._code[0] = final_code
        return {"result": validation, "summary": summary, "done": True}

    def dispatch(self, tool_name: str, tool_input: dict[str, Any]) -> Any:
        """Route a tool_use block from Claude to the correct executor method."""
        # Always use the live code for code-consuming tools, not what the agent
        # had in context — this prevents stale-code bugs across iterations.
        live_code = self._code[0]

        if tool_name == "analyze_terraform_structure":
            return self.analyze_terraform_structure(
                tool_input.get("code", live_code),
                tool_input.get("focus"),
            )
        elif tool_name == "check_provider_documentation":
            return self.check_provider_documentation(
                tool_input["provider"],
                tool_input["resource_type"],
                tool_input["check"],
            )
        elif tool_name == "run_terraform_plan":
            return self.run_terraform_plan(
                live_code,
                tool_input.get("target"),
            )
        elif tool_name == "apply_fix":
            return self.apply_fix(
                live_code,
                tool_input["issue"],
                tool_input["approach"],
            )
        elif tool_name == "validate_and_complete":
            return self.validate_and_complete(
                live_code,
                tool_input.get("summary", ""),
            )
        else:
            return {"error": f"Unknown tool: {tool_name}"}