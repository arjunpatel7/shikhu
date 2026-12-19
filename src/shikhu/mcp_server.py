"""MCP server and App UI bridge for Shikhu.

Exposes model-visible tools (`open_shikhu`, `quiz_inline`) backed by a bundled
MCP App HTML resource (`ui://shikhu/app.html`) and app-only tools for live
state refresh, answer submission, and path-contained file reading.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from shikhu import service
from shikhu.commands.utils import UnknownGitRefError

APP_URI = "ui://shikhu/app.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
DEFAULT_QUESTION_LIMIT = 20

RESOURCE_META: dict[str, Any] = {
    "ui": {
        "prefersBorder": False,
        "csp": {
            "resourceDomains": [
                "https://fonts.googleapis.com",
                "https://fonts.gstatic.com",
            ]
        },
    }
}

PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {
                "type": "aux_pane",
                "title": "Shikhu",
                "hideFloatingComposer": True,
            }
        ]
    },
}

INLINE_META: dict[str, Any] = {"ui": {"resourceUri": APP_URI}}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}


def _import_server_cls() -> tuple[type[Any], type[Exception]]:
    """Import MCPServer (mcp>=2) or FastMCP (mcp 1.x) and ToolError, with an install hint."""
    try:
        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError

        return MCPServer, ToolError
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP
            from mcp.server.fastmcp.exceptions import ToolError

            return FastMCP, ToolError
        except ImportError as exc:
            raise ImportError(
                "Shikhu MCP server requires the optional 'mcp' extra. "
                "Install it with: uv tool install 'shikhu[mcp]'"
            ) from exc


# Typed MCP output models (emitted as outputSchema + structuredContent).
# Service/store return plain dicts; these add abs_path for UI file links and
# enforce at the schema boundary that QuizQuestion never carries expected_answer.


class FileCoverage(BaseModel):
    """Per-file coverage row shown as chips in the UI."""

    file_path: str
    abs_path: str
    golden: int
    target: int
    covered: bool
    status: str
    large_change: bool = False


class CoverageSummary(BaseModel):
    """Aggregate covered/partial/not-started counts for the progress bar."""

    total: int
    covered: int
    partial: int
    not_started: int
    percent: float


class CoveragePayload(BaseModel):
    """Full coverage snapshot + push-gate status for the active scope."""

    since: str | None = None
    extensions: str
    min_goldens: int | None = None
    files: list[FileCoverage] = Field(default_factory=list)
    large_files: list[str] = Field(default_factory=list)
    needs_review: list[str] = Field(default_factory=list)
    passed: bool
    summary: CoverageSummary


class QuizQuestion(BaseModel):
    """Public MCQ sent to the UI/model — deliberately omits expected_answer."""

    id: int
    file_path: str
    abs_path: str
    files: list[str] = Field(default_factory=list)
    question_text: str
    choices: list[str] = Field(default_factory=list)
    pending_revalidation: bool = False
    stale: bool = False


class ShikhuState(BaseModel):
    """Top-level payload returned by open_shikhu, quiz_inline, and app_get_state."""

    repo_root: str
    since: str | None = None
    file: str | None = None
    coverage: CoveragePayload
    questions: list[QuizQuestion] = Field(default_factory=list)


class AnswerResult(BaseModel):
    """Grading verdict returned only to the app after the user submits a choice."""

    question_id: int
    file_path: str
    correct: bool
    golden: bool
    expected_answer: str
    explanation: str | None = None
    status: str


class SubmitAnswerOutput(BaseModel):
    """Payload for app_submit_answer: grading verdict plus refreshed live coverage."""

    result: AnswerResult
    coverage: CoveragePayload
    questions: list[QuizQuestion] = Field(default_factory=list)


class FileContentOutput(BaseModel):
    """Payload for app_read_file powering the cross-host Code Peek drawer."""

    file_path: str
    abs_path: str
    content: str
    total_lines: int
    line_start: int
    line_end: int


def _resolve_repo_root(repo_root: str | None = None) -> Path:
    raw = repo_root or os.environ.get("SHIKHU_REPO_ROOT")
    return Path(raw).expanduser().resolve() if raw else Path.cwd().resolve()


def _abs_path(root: Path, rel_path: str) -> str:
    return str((root / rel_path).resolve())


def _build_state(
    repo_root: str | None = None,
    since: str | None = None,
    file: str | None = None,
) -> ShikhuState:
    root = _resolve_repo_root(repo_root)
    effective_since = since or None

    try:
        raw_cov = service.compute_coverage(
            since=effective_since,
            min_goldens=1 if effective_since else None,
            repo_root=root,
        )
    except UnknownGitRefError:
        effective_since = None
        raw_cov = service.compute_coverage(since=None, repo_root=root)

    raw_questions = service.select_quiz_questions(
        n=DEFAULT_QUESTION_LIMIT,
        file=file or None,
        since=None if file else effective_since,
        repo_root=root,
    )

    files = [
        FileCoverage(**item, abs_path=_abs_path(root, item["file_path"]))
        for item in raw_cov["files"]
    ]
    coverage = CoveragePayload(
        since=raw_cov["since"],
        extensions=raw_cov["extensions"],
        min_goldens=raw_cov["min_goldens"],
        files=files,
        large_files=raw_cov["large_files"],
        needs_review=raw_cov["needs_review"],
        passed=raw_cov["passed"],
        summary=CoverageSummary(**raw_cov["summary"]),
    )
    questions = [
        QuizQuestion(
            id=q["id"],
            file_path=q["file_path"],
            abs_path=_abs_path(root, q["file_path"]),
            files=q["files"],
            question_text=q["question_text"],
            choices=q["choices"],
            pending_revalidation=q["pending_revalidation"],
            stale=q["stale"],
        )
        for q in raw_questions
    ]
    return ShikhuState(
        repo_root=str(root),
        since=effective_since,
        file=file or None,
        coverage=coverage,
        questions=questions,
    )


def _read_contained_file(
    file_path: str,
    repo_root: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
) -> FileContentOutput:
    root = _resolve_repo_root(repo_root)
    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()

    try:
        rel_path = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path escapes repository root: {file_path}") from exc

    if not resolved.is_file():
        raise FileNotFoundError(f"File not found: {rel_path}")

    lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    total_lines = len(lines)
    start = max(1, line_start) if line_start is not None else 1
    end = min(total_lines, line_end) if line_end is not None else total_lines
    sliced = lines[start - 1 : end] if total_lines else []

    return FileContentOutput(
        file_path=rel_path.as_posix(),
        abs_path=str(resolved),
        content="".join(sliced),
        total_lines=total_lines,
        line_start=start,
        line_end=end if total_lines else 0,
    )


def _load_app_html() -> str:
    override = os.environ.get("SHIKHU_APP_HTML")
    if override:
        path = Path(override).expanduser()
    else:
        path = Path(__file__).parent / "_mcp_ui" / "app.html"
    return path.read_text(encoding="utf-8")


def create_server() -> Any:
    """Create and configure the Shikhu MCP server."""
    server_cls, tool_error_cls = _import_server_cls()
    server = server_cls("shikhu")

    @server.resource(
        APP_URI,
        name="Shikhu Quiz & Coverage App",
        mime_type=APP_MIME_TYPE,
        meta=RESOURCE_META,
    )
    def shikhu_app_html() -> str:
        return _load_app_html()

    @server.tool(
        name="open_shikhu",
        title="Shikhu",
        description="Open Shikhu live knowledge coverage and interactive quiz in the side pane.",
        meta=PANE_META,
    )
    def open_shikhu(
        repo_root: str | None = None,
        since: str | None = "main",
        file: str | None = None,
    ) -> ShikhuState:
        return _build_state(repo_root=repo_root, since=since, file=file)

    @server.tool(
        name="quiz_inline",
        title="Shikhu Inline Quiz",
        description="Render an interactive Shikhu quiz and coverage card inline in chat.",
        meta=INLINE_META,
    )
    def quiz_inline(
        repo_root: str | None = None,
        since: str | None = "main",
        file: str | None = None,
    ) -> ShikhuState:
        return _build_state(repo_root=repo_root, since=since, file=file)

    @server.tool(
        name="app_get_state",
        description="Fetch live coverage and unasked quiz questions for the Shikhu UI.",
        meta=APP_ONLY_META,
    )
    def app_get_state(
        repo_root: str | None = None,
        since: str | None = None,
        file: str | None = None,
    ) -> ShikhuState:
        return _build_state(repo_root=repo_root, since=since, file=file)

    @server.tool(
        name="app_submit_answer",
        description="Submit a quiz choice and optional quality rating, returning updated coverage.",
        meta=APP_ONLY_META,
    )
    def app_submit_answer(
        question_id: int,
        choice: str,
        accept: bool = False,
        reject: bool = False,
        skip: bool = False,
        quality_note: str = "",
        repo_root: str | None = None,
        since: str | None = None,
        file: str | None = None,
    ) -> SubmitAnswerOutput:
        root = _resolve_repo_root(repo_root)
        raw_result = service.record_quiz_answer(
            question_id,
            choice,
            accept=accept,
            reject=reject,
            skip=skip,
            quality_note=quality_note,
            repo_root=root,
        )
        state = _build_state(repo_root=str(root), since=since, file=file)
        return SubmitAnswerOutput(
            result=AnswerResult(**raw_result),
            coverage=state.coverage,
            questions=state.questions,
        )

    @server.tool(
        name="app_read_file",
        description="Read source lines for a file inside the repository for Code Peek.",
        meta=APP_ONLY_META,
    )
    def app_read_file(
        file_path: str,
        repo_root: str | None = None,
        line_start: int | None = None,
        line_end: int | None = None,
    ) -> FileContentOutput:
        try:
            return _read_contained_file(
                file_path=file_path,
                repo_root=repo_root,
                line_start=line_start,
                line_end=line_end,
            )
        except (ValueError, FileNotFoundError) as exc:
            raise tool_error_cls(str(exc)) from exc

    return server


mcp = create_server()


def main() -> None:
    """Run the Shikhu MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
