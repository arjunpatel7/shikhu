"""Shared utilities for CLI commands."""

import fnmatch
import os
import subprocess
from pathlib import Path

import typer
from rich.console import Console

console = Console()

COVERED_THRESHOLD = 3
# A file with more changed lines than this on a branch needs goldens on questions written
# since the branch started; re-checking older questions doesn't show you learned the change.
LARGE_CHANGE_LINES = 10

# A short file runs out of distinct things to ask after a question or two, and further
# questions repeat it, so it needs fewer goldens to count as covered. A heuristic for now.
SMALL_FILE_LINES = 75  # non-blank lines
SMALL_FILE_TARGET = 1


class UnknownGitRefError(ValueError):
    """Raised when a `--since` git ref does not resolve to a commit."""

    def __init__(self, ref: str):
        super().__init__(f"Unknown git ref for --since: {ref}")
        self.ref = ref


def _resolve_path(path: str, cwd: Path | str | None = None) -> str:
    if cwd is None or os.path.isabs(path):
        return path
    return str(Path(cwd) / path)


def golden_target(path: str, cwd: Path | str | None = None) -> int:
    """Golden questions `path` needs to count as covered: fewer for short files."""
    try:
        with open(_resolve_path(path, cwd), encoding="utf-8", errors="replace") as f:
            lines = sum(1 for line in f if line.strip())
    except OSError:
        return COVERED_THRESHOLD
    return SMALL_FILE_TARGET if lines < SMALL_FILE_LINES else COVERED_THRESHOLD


# Extensions tracked for question generation and coverage.
DEFAULT_EXTENSIONS = ".py,.js,.ts,.jsx,.tsx,.html,.css"
# Summaries also cover docs — kept as a superset of DEFAULT_EXTENSIONS so
# refresh's orphan pruning never deletes summaries that `shikhu summarize` created.
SUMMARY_EXTENSIONS = DEFAULT_EXTENSIONS + ",.md"


def ensure_api_key() -> None:
    """Exit with a friendly message if OPENROUTER_API_KEY is missing.

    Call at the top of commands that hit the OpenRouter API, so a misconfigured
    key fails once with instructions instead of once per file."""
    if os.environ.get("OPENROUTER_API_KEY"):
        return
    console.print("[red]OPENROUTER_API_KEY is not set.[/red]")
    if os.environ.get("INCEPTION_API_KEY"):
        console.print(
            "  Shikhu now uses OpenRouter instead of the Inception API directly, so "
            "[bold]INCEPTION_API_KEY[/bold] is no longer read."
        )
    console.print(
        "  Question and summary generation need an OpenRouter API key. Run "
        "[bold]shikhu init[/bold] to save one for every repo, or add "
        "[bold]OPENROUTER_API_KEY=...[/bold] to this repo's [bold].env[/bold] or your shell."
    )
    console.print("  Get a key at [link]https://openrouter.ai/keys[/link]")
    raise typer.Exit(code=1)


def _git_lines(*args: str, cwd: Path | str | None = None) -> list[str]:
    result = subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd)
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if line]


def resolve_changed_files(
    base: str,
    extensions: str = DEFAULT_EXTENSIONS,
    cwd: Path | str | None = None,
) -> list[str]:
    """Trackable files changed on this branch since `base`, plus uncommitted edits.

    Uses the merge base (`base...HEAD`), so commits that landed on `base` after
    branching don't count. Deleted files are excluded. Raises `UnknownGitRefError`
    if `base` isn't a valid commit."""
    verify = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if verify.returncode != 0:
        raise UnknownGitRefError(base)

    changed = set(_git_lines("diff", "--name-only", "--diff-filter=d", f"{base}...HEAD", cwd=cwd))
    changed |= set(_git_lines("diff", "--name-only", "--diff-filter=d", "HEAD", cwd=cwd))
    return [f for f in get_trackable_files(extensions, cwd=cwd) if f in changed]


def changed_files(
    base: str,
    extensions: str = DEFAULT_EXTENSIONS,
    cwd: Path | str | None = None,
) -> list[str]:
    """CLI wrapper around `resolve_changed_files` that exits with code 2 on an unknown ref."""
    try:
        return resolve_changed_files(base, extensions, cwd=cwd)
    except UnknownGitRefError:
        console.print(f"[red]Unknown git ref for --since:[/red] [bold]{base}[/bold]")
        raise typer.Exit(code=2) from None


def changed_line_counts(base: str, cwd: Path | str | None = None) -> dict[str, int]:
    """{path: lines added + removed} on this branch since `base`, plus uncommitted edits.

    Measured from the merge base, like changed_files. Binary files count as 0."""
    merge_base = _git_lines("merge-base", base, "HEAD", cwd=cwd)
    if not merge_base:
        return {}
    counts = {}
    for line in _git_lines("diff", "--numstat", "--no-renames", merge_base[0], cwd=cwd):
        added, removed, path = line.split("\t", 2)
        counts[path] = int(added) + int(removed) if added != "-" else 0
    return counts


def branch_start(base: str, cwd: Path | str | None = None) -> int:
    """Unix time of the commit this branch forked from `base` at.

    Follows first parents, so merging `base` into the branch later doesn't move it. With no
    commits of its own yet, the branch starts at HEAD."""
    own = _git_lines("rev-list", "--first-parent", f"{base}..HEAD", cwd=cwd)
    fork = _git_lines("log", "-1", "--format=%ct", f"{own[-1]}^1" if own else "HEAD", cwd=cwd)
    return int(fork[0]) if fork else 0


MAX_DIFF_LINES = 400  # keeps the writer's prompt bounded on a rewrite


def file_diff(base: str, path: str, cwd: Path | str | None = None) -> str:
    """What this branch changed in `path` since it left `base`, as a unified diff.

    Measured from the merge base and including uncommitted edits, like changed_line_counts.
    Empty when the file hasn't changed."""
    merge_base = _git_lines("merge-base", base, "HEAD", cwd=cwd)
    if not merge_base:
        return ""
    lines = _git_lines("diff", "--no-renames", merge_base[0], "--", path, cwd=cwd)
    if len(lines) > MAX_DIFF_LINES:
        lines = [*lines[:MAX_DIFF_LINES], f"... ({len(lines) - MAX_DIFF_LINES} more lines)"]
    return "\n".join(lines)


def _quizignore_patterns(path: Path | None = None, cwd: Path | str | None = None) -> list[str]:
    ignore_path = path or (Path(cwd) / ".quizignore" if cwd is not None else Path(".quizignore"))
    if not ignore_path.exists():
        return []
    lines = (line.strip() for line in ignore_path.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _quizignored(f: str, patterns: list[str]) -> bool:
    for p in patterns:
        if fnmatch.fnmatch(f, p) or fnmatch.fnmatch(os.path.basename(f), p):
            return True
        if f.startswith(p.rstrip("/") + "/"):
            return True
    return False


def _has_content(path: str, cwd: Path | str | None = None) -> bool:
    """False for an empty or whitespace-only file, like a bare __init__.py: there's nothing in
    it to ask about, so counting it would hold coverage below 100% forever."""
    full_path = _resolve_path(path, cwd)
    try:
        if os.path.getsize(full_path) > 256:
            return True
        with open(full_path, encoding="utf-8", errors="replace") as f:
            return bool(f.read().strip())
    except OSError:
        return True  # tracked but missing from disk: leave it to the caller, as before


def get_trackable_files(
    extensions: str = DEFAULT_EXTENSIONS,
    quizignore_path: Path | None = None,
    cwd: Path | str | None = None,
) -> list[str]:
    """Return repo files filtered by extensions and .quizignore, minus empty files."""
    result = subprocess.run(["git", "ls-files"], capture_output=True, text=True, cwd=cwd)
    if result.returncode != 0:
        return []

    ext_set = set(extensions.split(","))
    patterns = _quizignore_patterns(quizignore_path, cwd=cwd)
    return [
        f
        for f in result.stdout.strip().split("\n")
        if f
        and any(f.endswith(ext) for ext in ext_set)
        and not _quizignored(f, patterns)
        and _has_content(f, cwd=cwd)
    ]


def no_trackable_files_hint(
    extensions: str = DEFAULT_EXTENSIONS, cwd: Path | str | None = None
) -> str:
    """Why get_trackable_files() found nothing, and the exact next step.

    Says what was looked at, what was wrong and what to run, so someone (or an agent) with no
    other context can fix it."""
    if not _git_lines("rev-parse", "--is-inside-work-tree", cwd=cwd):
        return (
            "No trackable files: this folder isn't a git repository, and shikhu only reads files "
            "git knows about. Run shikhu inside your repo, or start one: `git init`, then "
            "`git add` your code."
        )
    ext_set = set(extensions.split(","))
    patterns = _quizignore_patterns(cwd=cwd)

    def matching(*args: str) -> list[str]:
        return [
            f
            for f in _git_lines("ls-files", *args, cwd=cwd)
            if any(f.endswith(e) for e in ext_set)
        ]

    tracked = matching()
    if tracked:
        kept = [f for f in tracked if not _quizignored(f, patterns)]
        if not kept:
            return (
                f"No trackable files: git tracks {len(tracked)} matching file(s), but .quizignore "
                "excludes all of them. Remove or narrow the patterns in .quizignore."
            )
        return (
            f"No trackable files: the {len(kept)} matching file(s) git tracks, like {kept[0]}, "
            "are empty, so there's nothing to ask about yet. Add code to them, commit it, and "
            "run this again."
        )
    # Files shikhu itself created (its skills) are quizignored, so they don't count as your code.
    untracked = [
        f for f in matching("--others", "--exclude-standard") if not _quizignored(f, patterns)
    ]
    if untracked:
        return (
            f"No trackable files: {len(untracked)} file(s) like {untracked[0]} exist but aren't "
            "committed or staged, and shikhu only reads files git tracks. Run `git add` on them "
            "(committing is optional), then run this again."
        )
    exts = extensions.replace(",", ", ")
    return (
        f"No trackable files: this repo has no code yet in {exts}. Write some, `git add` it, "
        "and run this again. For other languages, pass them with --extensions, "
        "e.g. --extensions .go,.rs"
    )
