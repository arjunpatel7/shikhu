"""Pure service layer for quiz selection, answer grading, and coverage calculation.

Shared by the CLI commands (`shikhu quiz`, `shikhu answer`, `shikhu coverage`)
and non-CLI callers such as the MCP server. Returns plain dicts and never raises
`typer.Exit` or prints to stdout.
"""

import json
from pathlib import Path

from shikhu import store
from shikhu.commands.utils import (
    DEFAULT_EXTENSIONS,
    LARGE_CHANGE_LINES,
    branch_start,
    changed_line_counts,
    get_trackable_files,
    golden_target,
    resolve_changed_files,
)
from shikhu.staleness import mark_stale_questions


def branch_change_context(
    since: str,
    files: list[str],
    repo_root: Path | str | None = None,
) -> tuple[list[str], int]:
    """Return ``(large_change_files, branch_start_ts)`` for ``files`` changed since ``since``.

    Files with more than ``LARGE_CHANGE_LINES`` added+removed only count questions
    written since the branch forked from ``since``.
    """
    lines = changed_line_counts(since, cwd=repo_root)
    large = sorted(f for f in files if lines.get(f, 0) > LARGE_CHANGE_LINES)
    fork_ts = branch_start(since, cwd=repo_root) if large else 0
    return large, fork_ts


def _decode_choices(raw_choices: object) -> list[str]:
    if isinstance(raw_choices, str):
        return json.loads(raw_choices)
    return list(raw_choices or [])


def select_quiz_questions(
    n: int = 5,
    file: str | None = None,
    since: str | None = None,
    repo_root: Path | str | None = None,
    *,
    _changed_files=None,
    _mark_stale=None,
) -> list[dict]:
    """Select up to ``n`` quiz questions without leaking ``expected_answer``.

    Priority order:
    1. When ``since`` is set, one branch-era unasked question per large-change file.
    2. Golden questions awaiting re-validation (``pending_revalidation = TRUE``).
    3. Fresh unasked questions.
    """
    if file and since:
        raise ValueError("Use --file or --since, not both.")

    store.init_db(repo_root=repo_root)
    if _mark_stale is not None:
        _mark_stale() if repo_root is None else _mark_stale(repo_root=repo_root)
    else:
        mark_stale_questions(repo_root=repo_root)

    scope: list[str] | None = None
    if file:
        scope = [file]
    elif since:
        if _changed_files is not None:
            scope = (
                _changed_files(since)
                if repo_root is None
                else _changed_files(since, cwd=repo_root)
            )
        else:
            scope = resolve_changed_files(since, cwd=repo_root)
        if not scope:
            return []

    raw_questions: list[dict] = []
    if since and scope:
        large_files, fork_ts = branch_change_context(since, scope, repo_root=repo_root)
        for path in large_files:
            if len(raw_questions) < n:
                new = store.get_unasked_questions(
                    limit=1,
                    file_paths=[path],
                    created_since=fork_ts,
                    repo_root=repo_root,
                )
                seen = {q["id"] for q in raw_questions}
                raw_questions += [q for q in new if q["id"] not in seen]

    for pick in (store.get_revalidation_questions, store.get_unasked_questions):
        if len(raw_questions) < n:
            seen = {q["id"] for q in raw_questions}
            more = pick(limit=n, file_paths=scope, repo_root=repo_root)
            raw_questions += [q for q in more if q["id"] not in seen][: n - len(raw_questions)]

    if not raw_questions:
        return []

    files_by_q = store.get_question_files([q["id"] for q in raw_questions], repo_root=repo_root)
    return [
        {
            "id": q["id"],
            "file_path": q["file_path"],
            "files": files_by_q.get(q["id"], [q["file_path"]]),
            "question_text": q["question_text"],
            "choices": _decode_choices(q.get("choices")),
            "pending_revalidation": bool(q.get("pending_revalidation")),
            "stale": bool(q.get("stale")),
            "seed_query_ids": q.get("seed_query_ids"),
            "seed_query_source": q.get("seed_query_source"),
        }
        for q in raw_questions
    ]


def apply_question_feedback(
    question_id: int,
    *,
    correct: bool,
    pending_revalidation: bool,
    was_golden: bool = False,
    accept: bool = False,
    reject: bool = False,
    skip: bool = False,
    promote_golden: bool | None = None,
    quality_note: str = "",
    repo_root: Path | str | None = None,
) -> tuple[bool, str]:
    """Apply re-validation, quality-flag, and golden-promotion transitions.

    Returns ``(golden, status)``.
    """
    if accept and reject:
        raise ValueError("Cannot specify both accept and reject.")

    if pending_revalidation:
        if not correct or reject:
            store.discard_revalidation(question_id, repo_root=repo_root)
            return False, "retired"
        if accept:
            store.reinstate_golden(question_id, repo_root=repo_root)
            return True, "revalidated"
        return False, "pending_revalidation"

    if reject:
        store.flag_question(
            question_id,
            quality_flag="bad",
            quality_note=quality_note.strip(),
            repo_root=repo_root,
        )
        return was_golden, "rejected"

    if accept:
        store.flag_question(question_id, quality_flag="good", repo_root=repo_root)
        should_promote = correct if promote_golden is None else (correct and promote_golden)
        if should_promote:
            store.mark_golden(question_id, repo_root=repo_root)
            return True, "golden"
        return was_golden, "good"

    return was_golden, "graded"


def record_quiz_answer(
    question_id: int,
    choice: str,
    *,
    accept: bool = False,
    reject: bool = False,
    skip: bool = False,
    quality_note: str = "",
    respondent: str | None = None,
    repo_root: Path | str | None = None,
) -> dict:
    """Grade ``choice`` (case-insensitively) for ``question_id`` and apply feedback transitions."""
    if accept and reject:
        raise ValueError("Cannot specify both accept and reject.")

    store.init_db(repo_root=repo_root)
    q = store.get_question(question_id, repo_root=repo_root)
    if q is None:
        raise LookupError(f"Question {question_id} not found.")

    choices = _decode_choices(q.get("choices"))
    choice_clean = choice.strip().lower()
    valid_letters = [chr(ord("a") + i) for i in range(len(choices))]
    if len(choice_clean) != 1 or choice_clean not in valid_letters:
        expected_range = f"{valid_letters[0]}-{valid_letters[-1]}" if valid_letters else "a-d"
        raise ValueError(f"Invalid choice {choice!r}; expected one of {expected_range}.")

    choice_idx = ord(choice_clean) - ord("a")
    user_answer = choices[choice_idx]
    expected = q["expected_answer"]
    correct = user_answer == expected

    store.grade_question(
        question_id,
        user_answer=user_answer,
        correct=correct,
        respondent=respondent or "human",
        repo_root=repo_root,
    )

    golden, status = apply_question_feedback(
        question_id,
        correct=correct,
        pending_revalidation=bool(q.get("pending_revalidation")),
        was_golden=bool(q.get("golden")),
        accept=accept,
        reject=reject,
        skip=skip,
        quality_note=quality_note,
        repo_root=repo_root,
    )

    return {
        "question_id": question_id,
        "file_path": q["file_path"],
        "correct": correct,
        "golden": golden,
        "expected_answer": expected,
        "explanation": q.get("explanation"),
        "status": status,
    }


def compute_coverage(
    since: str | None = None,
    extensions: str | None = None,
    min_goldens: int | None = None,
    repo_root: Path | str | None = None,
    *,
    _get_trackable_files=None,
    _changed_files=None,
    _mark_stale=None,
) -> dict:
    """Compute per-file knowledge coverage, summary counts, and gate status."""
    store.init_db(repo_root=repo_root)
    if _mark_stale is not None:
        _mark_stale() if repo_root is None else _mark_stale(repo_root=repo_root)
    else:
        mark_stale_questions(repo_root=repo_root)

    ext = extensions or DEFAULT_EXTENSIONS
    if since:
        if _changed_files is not None:
            trackable = (
                _changed_files(since, ext)
                if repo_root is None
                else _changed_files(since, ext, cwd=repo_root)
            )
        else:
            trackable = resolve_changed_files(since, ext, cwd=repo_root)
    else:
        if _get_trackable_files is not None:
            trackable = (
                _get_trackable_files(ext)
                if repo_root is None
                else _get_trackable_files(ext, cwd=repo_root)
            )
        else:
            trackable = get_trackable_files(ext, cwd=repo_root)

    if not trackable:
        return {
            "since": since,
            "extensions": ext,
            "min_goldens": min_goldens,
            "files": [],
            "large_files": [],
            "needs_review": [],
            "passed": True,
            "summary": {
                "total": 0,
                "covered": 0,
                "partial": 0,
                "not_started": 0,
                "percent": 0.0,
            },
        }

    golden_map = store.get_golden_counts(repo_root=repo_root)
    large_files: list[str] = []
    if since:
        large_files, fork_ts = branch_change_context(since, trackable, repo_root=repo_root)
        if large_files:
            new_golden = store.get_golden_counts(created_since=fork_ts, repo_root=repo_root)
            golden_map = {**golden_map, **{f: new_golden.get(f, 0) for f in large_files}}

    large_set = set(large_files)
    files: list[dict] = []
    covered_count = 0
    partial_count = 0
    not_started_count = 0

    for f in trackable:
        target = min_goldens if min_goldens is not None else golden_target(f, cwd=repo_root)
        golden = golden_map.get(f, 0)
        if golden >= target:
            status = "covered"
            covered_count += 1
        elif golden > 0:
            status = "partial"
            partial_count += 1
        else:
            status = "none"
            not_started_count += 1
        files.append(
            {
                "file_path": f,
                "golden": golden,
                "target": target,
                "covered": golden >= target,
                "status": status,
                "large_change": f in large_set,
            }
        )

    total = len(trackable)
    needs_review = sorted(r["file_path"] for r in files if not r["covered"])

    return {
        "since": since,
        "extensions": ext,
        "min_goldens": min_goldens,
        "files": files,
        "large_files": large_files,
        "needs_review": needs_review,
        "passed": len(needs_review) == 0,
        "summary": {
            "total": total,
            "covered": covered_count,
            "partial": partial_count,
            "not_started": not_started_count,
            "percent": (covered_count / total * 100.0) if total else 0.0,
        },
    }
