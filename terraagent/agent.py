"""
TerraAgent core agentic loop.

This is the heart of the system. The agent runs a stateful message loop
where Claude decides — at each iteration — which tool to call next based
on everything it has seen so far: the original code, all prior analyses,
plan output, applied fixes, and validation results.

The loop continues until Claude calls `validate_and_complete` (signaling
it is satisfied the code is correct) or until MAX_ITERATIONS is reached
as a safety guard.

Design philosophy: the agent owns the *strategy* (what to fix, in what
order, when to stop), while the ToolExecutor owns the *execution* (the
actual analysis, plan simulation, and code generation). This separation
keeps each layer focused and independently testable.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

import anthropic
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn

from .tools import TOOL_DEFINITIONS, ToolExecutor

MAX_ITERATIONS = 10

# Visual labels and colors for each tool, used in the Rich console output
TOOL_DISPLAY = {
    "analyze_terraform_structure":  ("🔍", "cyan",         "Analyzing structure"),
    "check_provider_documentation": ("📚", "magenta",      "Checking provider docs"),
    "run_terraform_plan":           ("⚡", "yellow",        "Running terraform plan"),
    "apply_fix":                    ("🔧", "green",         "Applying fix"),
    "validate_and_complete":        ("✅", "bright_green",  "Validating"),
}

# The agent's system prompt. This defines the loop strategy and rules
# that guide Claude's tool-calling behavior across all iterations.
SYSTEM_PROMPT = (
    "You are TerraAgent, an autonomous Terraform infrastructure agent. "
    "You MUST use tools at every step — never reply with plain text alone.\n\n"
    "Loop strategy (follow this order):\n"
    "1. Call analyze_terraform_structure to inventory all issues.\n"
    "2. Call check_provider_documentation for any resource types you need to verify.\n"
    "3. Call run_terraform_plan to confirm which errors terraform would emit.\n"
    "4. Call apply_fix for each category of issue — one call per logical group "
    "   (e.g., one call for all missing variable declarations, one for security groups).\n"
    "5. Call run_terraform_plan again to confirm fixes resolved the errors.\n"
    "6. Call validate_and_complete when the code is correct, secure, and complete.\n\n"
    "Rules:\n"
    "- Always pass the LATEST code when calling apply_fix, run_terraform_plan, "
    "  or validate_and_complete.\n"
    "- apply_fix must return the FULL corrected HCL file — not a diff.\n"
    "- Be efficient: max 10 tool calls total.\n"
    "- Pay attention to: missing variable declarations, missing version constraints, "
    "  missing backend configuration, overly permissive security group rules, "
    "  auto-assigned public IPs, and missing resource tags."
)


@dataclass
class AgentStep:
    """A single recorded step in the agent's execution trace."""
    iteration: int
    tool_name: str
    tool_input: dict[str, Any]
    result: Any
    is_final: bool = False


@dataclass
class AgentResult:
    """The final output returned after the agent loop completes."""
    original_code: str
    final_code: str
    summary: str
    steps: list[AgentStep] = field(default_factory=list)
    iterations: int = 0
    success: bool = True
    error: str | None = None


def run_agent(
    code: str,
    verbose: bool = False,
    on_step: Callable[[str, str], None] | None = None,
    api_key: str | None = None,
) -> AgentResult:
    """
    Run the TerraAgent agentic loop on a block of Terraform HCL.

    Args:
        code:     The raw Terraform HCL string to analyze and fix.
        verbose:  If True, print raw tool inputs/outputs to stdout.
        on_step:  Optional callback(tool_name, description) for UI integration.
        api_key:  Anthropic API key (falls back to ANTHROPIC_API_KEY env var).

    Returns:
        AgentResult with the final corrected code, summary, and full step trace.
    """
    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    console = Console()

    # The code holder is a single-element list used as a mutable reference.
    # ToolExecutor.apply_fix updates code_holder[0] in place, so every
    # subsequent tool call automatically works with the latest version.
    code_holder = [code]
    executor = ToolExecutor(client=client, current_code_holder=code_holder)

    messages: list[dict] = [
        {
            "role": "user",
            "content": (
                "Analyze and fix this Terraform code. Use your tools systematically:\n\n"
                f"```hcl\n{code}\n```"
            ),
        }
    ]

    steps: list[AgentStep] = []
    iteration = 0
    done = False
    final_summary = ""

    console.print(
        Panel(
            "[bold cyan]TerraAgent[/bold cyan] starting agent loop",
            border_style="cyan",
        )
    )

    try:
        while not done and iteration < MAX_ITERATIONS:
            iteration += 1

            with Progress(
                SpinnerColumn(),
                TextColumn(f"[cyan]Iteration {iteration}[/cyan] — agent reasoning..."),
                transient=True,
                console=console,
            ) as progress:
                progress.add_task("thinking")
                response = client.messages.create(
                    model="claude-sonnet-4-20250514",
                    max_tokens=2048,
                    system=SYSTEM_PROMPT,
                    tools=TOOL_DEFINITIONS,
                    messages=messages,
                )

            # Add the assistant's response to the running message history
            messages.append({"role": "assistant", "content": response.content})

            # Surface any reasoning text the agent emitted alongside tool calls
            for block in response.content:
                if hasattr(block, "text") and block.text.strip():
                    if verbose:
                        console.print(
                            f"[dim italic]Agent: {block.text.strip()}[/dim italic]"
                        )

            # Collect all tool_use blocks from this response
            tool_use_blocks = [b for b in response.content if b.type == "tool_use"]

            if not tool_use_blocks:
                # Agent decided to stop without calling validate_and_complete
                console.print(
                    "[yellow]Agent stopped without calling validate_and_complete.[/yellow]"
                )
                done = True
                break

            # Execute each tool call and collect results
            tool_results = []
            for tool_use in tool_use_blocks:
                tool_name = tool_use.name
                tool_input = tool_use.input
                icon, color, label = TOOL_DISPLAY.get(tool_name, ("⚙", "white", tool_name))

                console.print(f"  {icon}  [{color}]{label}[/{color}]", end="")
                if tool_name == "apply_fix":
                    console.print(f"  [dim]↳ {tool_input.get('issue', '')}[/dim]")
                elif tool_name == "check_provider_documentation":
                    console.print(
                        f"  [dim]↳ {tool_input.get('provider')}"
                        f"/{tool_input.get('resource_type')}[/dim]"
                    )
                else:
                    console.print()

                if on_step:
                    on_step(tool_name, label)

                # Execute the tool
                result = executor.dispatch(tool_name, tool_input)

                # Record the step for the final AgentResult
                is_final = tool_name == "validate_and_complete"
                steps.append(
                    AgentStep(
                        iteration=iteration,
                        tool_name=tool_name,
                        tool_input=tool_input,
                        result=result,
                        is_final=is_final,
                    )
                )

                if is_final:
                    if isinstance(result, dict):
                        final_summary = result.get("summary", "")
                        validation_text = result.get("result", "")
                        if "PASSED" in validation_text.upper():
                            console.print(
                                Panel(
                                    f"[bold green]✓ Validation passed[/bold green]\n"
                                    f"{validation_text}",
                                    border_style="green",
                                    title="Final validation",
                                )
                            )
                        else:
                            console.print(
                                Panel(
                                    f"[yellow]{validation_text}[/yellow]",
                                    border_style="yellow",
                                    title="Validation result",
                                )
                            )
                    done = True

                # Serialize the result for the tool_result message
                result_content = (
                    json.dumps(result) if isinstance(result, dict) else str(result)
                )

                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use.id,
                        "content": result_content,
                    }
                )

            # Feed all tool results back into the message history for the next iteration
            messages.append({"role": "user", "content": tool_results})

    except anthropic.APIError as e:
        return AgentResult(
            original_code=code,
            final_code=code_holder[0],
            summary="",
            steps=steps,
            iterations=iteration,
            success=False,
            error=str(e),
        )

    return AgentResult(
        original_code=code,
        final_code=code_holder[0],
        summary=final_summary,
        steps=steps,
        iterations=iteration,
        success=True,
    )