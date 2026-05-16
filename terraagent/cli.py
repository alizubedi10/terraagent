"""
TerraAgent CLI — entry point for the `terraagent` command.

Usage examples:
    terraagent scan ./infra/
    terraagent scan main.tf
    terraagent scan main.tf --output fixed.tf
    terraagent scan main.tf --dry-run --show-diff
    terraagent scan main.tf --verbose
"""

import sys
from pathlib import Path

import click
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich import box

from . import __version__
from .agent import run_agent

console = Console()

BANNER = """
 ████████╗███████╗██████╗ ██████╗  █████╗
    ██╔══╝██╔════╝██╔══██╗██╔══██╗██╔══██╗
    ██║   █████╗  ██████╔╝██████╔╝███████║
    ██║   ██╔══╝  ██╔══██╗██╔══██╗██╔══██║
    ██║   ███████╗██║  ██║██║  ██║██║  ██║
    ╚═╝   ╚══════╝╚═╝  ╚═╝╚═╝  ╚═╝╚═╝  ╚═╝
     █████╗  ██████╗ ███████╗███╗   ██╗████████╗
    ██╔══██╗██╔════╝ ██╔════╝████╗  ██║╚══██╔══╝
    ███████║██║  ███╗█████╗  ██╔██╗ ██║   ██║
    ██╔══██║██║   ██║██╔══╝  ██║╚██╗██║   ██║
    ██║  ██║╚██████╔╝███████╗██║ ╚████║   ██║
    ╚═╝  ╚═╝ ╚═════╝ ╚══════╝╚═╝  ╚═══╝   ╚═╝
"""


def collect_terraform_files(path: Path) -> list[Path]:
    """
    Collect all .tf files from a path, which may be a single file or a directory.
    Skips .terraform/ directories (provider cache) to avoid noise.
    """
    if path.is_file():
        if path.suffix != ".tf":
            raise click.BadParameter(f"{path} is not a .tf file")
        return [path]
    if path.is_dir():
        files = [
            f for f in path.rglob("*.tf")
            if ".terraform" not in f.parts
        ]
        if not files:
            raise click.BadParameter(f"No .tf files found in {path}")
        return sorted(files)
    raise click.BadParameter(f"{path} does not exist")


def concatenate_tf_files(files: list[Path]) -> str:
    """
    Merge multiple .tf files into a single string with file-boundary comments.
    This gives the agent full context across modules and resources.
    """
    parts = []
    for f in files:
        parts.append(f"# === {f} ===")
        parts.append(f.read_text(encoding="utf-8"))
        parts.append("")
    return "\n".join(parts)


def write_output(result_code: str, source_files: list[Path], output: Path | None) -> None:
    """
    Write the corrected code back to disk. If output is specified, write there.
    If not and input was a single file, overwrite in place.
    For multi-file inputs, write to a merged output file in the same directory.
    """
    if output:
        output.write_text(result_code, encoding="utf-8")
        console.print(f"[green]✓[/green] Written to [bold]{output}[/bold]")
    elif len(source_files) == 1:
        source_files[0].write_text(result_code, encoding="utf-8")
        console.print(f"[green]✓[/green] Updated [bold]{source_files[0]}[/bold] in place")
    else:
        out = source_files[0].parent / "terraagent_fixed.tf"
        out.write_text(result_code, encoding="utf-8")
        console.print(
            f"[green]✓[/green] Merged corrected code written to [bold]{out}[/bold]"
        )


@click.group()
@click.version_option(version=__version__, prog_name="terraagent")
def main():
    """TerraAgent — autonomous Terraform self-correction engine powered by Claude."""
    pass


@main.command()
@click.argument("path", type=click.Path(exists=True))
@click.option(
    "--output", "-o",
    type=click.Path(),
    default=None,
    help="Write corrected code to this file instead of modifying in place.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print corrected code to stdout without writing to disk.",
)
@click.option(
    "--verbose", "-v",
    is_flag=True,
    default=False,
    help="Show detailed agent reasoning at each step.",
)
@click.option(
    "--show-diff",
    is_flag=True,
    default=False,
    help="Show corrected code in the terminal after completion.",
)
def scan(path, output, dry_run, verbose, show_diff):
    """
    Scan a Terraform file or directory and run the agentic correction loop.

    PATH can be a single .tf file or a directory containing .tf files.

    \b
    Examples:
        terraagent scan ./infra/
        terraagent scan main.tf
        terraagent scan main.tf --output fixed.tf
        terraagent scan main.tf --dry-run --show-diff
    """
    console.print(f"[bold cyan]{BANNER}[/bold cyan]")
    console.print(f"  [dim]v{__version__} · powered by Claude[/dim]\n")

    # Collect files from the provided path
    try:
        tf_files = collect_terraform_files(Path(path))
    except click.BadParameter as e:
        console.print(f"[red]Error:[/red] {e}")
        sys.exit(1)

    console.print(f"[cyan]Found {len(tf_files)} .tf file(s):[/cyan]")
    for f in tf_files:
        console.print(f"  [dim]→[/dim] {f}")
    console.print()

    original_code = concatenate_tf_files(tf_files)

    # Run the agentic correction loop
    result = run_agent(
        code=original_code,
        verbose=verbose,
    )

    if not result.success:
        console.print(
            Panel(f"[red]Agent failed:[/red] {result.error}", border_style="red")
        )
        sys.exit(1)

    console.print()

    # Print the execution trace as a summary table
    table = Table(
        title="Agent execution trace",
        box=box.SIMPLE_HEAVY,
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("Step", style="dim", width=5)
    table.add_column("Tool", style="cyan", width=32)
    table.add_column("Iteration", style="dim", width=10)

    for i, step in enumerate(result.steps, 1):
        table.add_row(str(i), step.tool_name, str(step.iteration))

    console.print(table)
    console.print()

    if result.summary:
        console.print(
            Panel(
                result.summary,
                title="[bold]Correction summary[/bold]",
                border_style="green",
            )
        )
        console.print()

    if show_diff or dry_run:
        console.print(
            Panel(
                Syntax(result.final_code, "hcl", theme="monokai", line_numbers=True),
                title="[bold]Corrected Terraform[/bold]",
                border_style="green",
            )
        )

    if not dry_run:
        write_output(result.final_code, tf_files, Path(output) if output else None)
    else:
        console.print("[yellow]Dry run — no files written.[/yellow]")

    console.print(
        f"\n[bold green]✓ Done[/bold green] — "
        f"{len(result.steps)} tool calls across {result.iterations} iteration(s)"
    )


if __name__ == "__main__":
    main()