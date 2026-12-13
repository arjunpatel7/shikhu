"""shikhu coverage — print knowledge-coverage report."""

import typer
from rich.panel import Panel
from rich.table import Table

from shikhu import service
from shikhu.commands.utils import (
    COVERED_THRESHOLD,
    DEFAULT_EXTENSIONS,
    LARGE_CHANGE_LINES,
    SMALL_FILE_LINES,
    SMALL_FILE_TARGET,
    UnknownGitRefError,
    changed_files,
    console,
    get_trackable_files,
    no_trackable_files_hint,
)
from shikhu.staleness import mark_stale_questions
from shikhu.update_check import print_update_nudge, start_update_check


def coverage(
    extensions: str = typer.Option(DEFAULT_EXTENSIONS, help="File extensions to track."),
    queue: int = typer.Option(
        5, "--queue", help="How many least-covered files to surface as a study queue. 0 hides it."
    ),
    since: str = typer.Option(
        None, "--since", help="Only report files changed since this git ref (e.g. main)."
    ),
    check: bool = typer.Option(
        False, "--check", help="Exit 1 if any reported file has fewer than --min fresh goldens."
    ),
    min_golden: int = typer.Option(
        None,
        "--min",
        help=(
            f"Golden questions every file needs to count as covered. Default: each file's own target, "
            f"{SMALL_FILE_TARGET} under {SMALL_FILE_LINES} non-blank lines and {COVERED_THRESHOLD} otherwise "
            "(1 with --check)."
        ),
    ),
):
    """Print a knowledge-coverage report."""
    start_update_check()
    # One bar for every file when asked for (--min, or 1 for --check); otherwise each file's own.
    override = min_golden if min_golden is not None else (1 if check else None)

    try:
        report = service.compute_coverage(
            since=since,
            extensions=extensions,
            min_goldens=override,
            _get_trackable_files=get_trackable_files,
            _changed_files=changed_files,
            _mark_stale=mark_stale_questions,
        )
    except UnknownGitRefError as exc:
        console.print(f"[red]Unknown git ref for --since:[/red] [bold]{exc.ref}[/bold]")
        raise typer.Exit(code=2) from None

    files = report["files"]
    if not files:
        if since:
            console.print(f"No changed trackable files since [bold]{since}[/bold].")
        else:
            console.print(no_trackable_files_hint(extensions))
        return

    fully_covered = [
        (r["file_path"], r["golden"], r["target"]) for r in files if r["status"] == "covered"
    ]
    partial = [
        (r["file_path"], r["golden"], r["target"]) for r in files if r["status"] == "partial"
    ]
    no_coverage = [r["file_path"] for r in files if r["status"] == "none"]
    large = report["large_files"]
    summary = report["summary"]

    # Header
    console.print()
    console.print(
        Panel(
            f"[bold]{summary['covered']}[/bold]/{summary['total']} {'changed ' if since else ''}files fully covered  |  "
            f"[yellow]{summary['partial']}[/yellow] in progress  |  "
            f"[dim]{summary['not_started']}[/dim] not started",
            title="[bold]Knowledge Coverage[/bold]",
            subtitle=f"{summary['percent']:.0f}% complete",
            border_style="blue",
        )
    )

    # Study queue: lowest-golden files first, alphabetical as tiebreaker.
    # Files already at threshold drop out — nothing to study there.
    if queue > 0:
        candidates = sorted(
            (r for r in files if not r["covered"]),
            key=lambda r: (r["golden"], r["file_path"]),
        )[:queue]
        if candidates:
            body = "\n".join(
                f"  [bold]{i}.[/bold] {r['file_path']}  [dim]({r['golden']}/{r['target']} golden)[/dim]"
                for i, r in enumerate(candidates, 1)
            )
            console.print()
            console.print(
                Panel(
                    body,
                    title="[bold]Study these next[/bold]",
                    subtitle="[dim]/shikhu-study <file> then `shikhu generate-from-study <file>`[/dim]",
                    border_style="magenta",
                )
            )

    # Detailed table if there's anything to show
    if fully_covered or partial:
        table = Table(
            show_header=True, header_style="bold", show_lines=False, pad_edge=False, box=None
        )
        table.add_column("File", style="bold")
        table.add_column("Golden", justify="center", width=8)
        table.add_column("Progress", width=20)

        for f, n, tgt in sorted(fully_covered):
            bar = _progress_str(n, tgt)
            table.add_row(f, f"[green]{n}/{tgt}[/green]", bar)

        for f, n, tgt in sorted(partial, key=lambda x: x[1], reverse=True):
            bar = _progress_str(n, tgt)
            table.add_row(f, f"[yellow]{n}/{tgt}[/yellow]", bar)

        console.print()
        console.print(table)

    # Unexplored files
    if no_coverage:
        console.print()
        console.print(f"[dim]  {len(no_coverage)} files with no coverage yet:[/dim]")
        for f in sorted(no_coverage):
            console.print(f"[dim]    {f}[/dim]")

    if large:
        console.print()
        console.print(
            f"[dim]  {len(large)} file(s) changed by more than {LARGE_CHANGE_LINES} lines only count "
            f"questions written since this branch started.[/dim]"
        )

    console.print()
    print_update_nudge()

    if check:
        needs_review = report["needs_review"]
        if needs_review:
            scope = f" --since {since}" if since else ""
            console.print(
                f"[red]x[/red] {len(needs_review)} file(s) below {override} fresh golden question(s)."
            )
            if set(needs_review) - set(large):
                console.print(
                    f"  Run [bold]shikhu quiz{scope}[/bold] (or [bold]shikhu refresh{scope}[/bold] if out of questions)."
                )
            if set(needs_review) & set(large):
                console.print(
                    "  For a file you changed a lot, re-checking older questions won't do it. Ask about "
                    "your change with [bold]/shikhu-inquiry[/bold], then run "
                    f"[bold]shikhu generate-from-study <file>{scope}[/bold] and "
                    "[bold]shikhu quiz --file <file>[/bold]."
                )
            raise typer.Exit(code=1)
        console.print(
            f"[green]>[/green] All files have at least {override} fresh golden question(s)."
        )


def _progress_str(current: int, target: int) -> str:
    filled = min(current, target)
    empty = target - filled
    return "[green]" + "=" * filled + "[/green]" + "[dim]" + "-" * empty + "[/dim]"
