"""Tests for the quiz/coverage service layer, dynamic DB_PATH, quiz --json, and shikhu answer."""

import json
import os
import subprocess

import pytest
from conftest import _insert_questions, runner

import shikhu.service as service
import shikhu.store as store
from shikhu.cli import app
from shikhu.commands.utils import UnknownGitRefError


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _commit_at(cwd, when, *args):
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when},
    )


def _make_external_repo(tmp_path):
    """Create a standalone git repo in tmp_path/other_repo without chdir'ing into it."""
    repo = tmp_path / "other_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "small.py").write_text("x = 1\n")
    (repo / "big.py").write_text("x = 1\n")
    _git(repo, "add", ".")
    _commit_at(repo, "2026-01-01T00:00:00Z", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "big.py").write_text("".join(f"x{i} = {i}\n" for i in range(20)))
    (repo / "small.py").write_text("x = 2\n")
    _commit_at(repo, "2026-01-02T00:00:00Z", "-am", "feature work")
    return repo


# --- Dynamic DB_PATH ---


def test_get_db_path_precedence(tmp_path, monkeypatch):
    """repo_root > explicit store.DB_PATH > dynamic cwd/coverage.db."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    # repo_root wins even when store.DB_PATH is set by fixture
    assert store.get_db_path(repo_root=repo_a) == str(repo_a / "coverage.db")

    # explicit store.DB_PATH wins over cwd when repo_root is None
    explicit = str(tmp_path / "explicit.db")
    monkeypatch.setattr(store, "DB_PATH", explicit)
    monkeypatch.chdir(repo_a)
    assert store.get_db_path() == explicit

    # when DB_PATH is None, get_db_path follows cwd dynamically
    monkeypatch.setattr(store, "DB_PATH", None)
    assert store.get_db_path() == str(repo_a / "coverage.db")
    monkeypatch.chdir(repo_b)
    assert store.get_db_path() == str(repo_b / "coverage.db")


def test_clean_uses_dynamic_db_path(tmp_path, monkeypatch):
    """shikhu clean deletes the DB in the current working directory when DB_PATH is not pinned."""
    monkeypatch.setattr(store, "DB_PATH", None)
    monkeypatch.chdir(tmp_path)
    store.init_db()
    db_file = tmp_path / "coverage.db"
    assert db_file.exists()

    result = runner.invoke(app, ["clean", "--yes"])
    assert result.exit_code == 0, result.output
    assert not db_file.exists()


# --- select_quiz_questions ---


def test_select_quiz_questions_omits_expected_answer():
    _insert_questions("app.py", n=2)
    qs = service.select_quiz_questions(n=5)
    assert len(qs) == 1  # one per file when unscoped
    q = qs[0]
    assert set(q.keys()) >= {
        "id",
        "file_path",
        "question_text",
        "choices",
        "pending_revalidation",
        "stale",
    }
    assert "expected_answer" not in q
    assert isinstance(q["choices"], list)
    assert q["choices"] == ["A", "B", "C", "D"]


def test_select_quiz_questions_file_and_since_raises():
    with pytest.raises(ValueError, match="Use --file or --since"):
        service.select_quiz_questions(file="a.py", since="main")


def test_select_quiz_questions_with_explicit_repo_root(tmp_path):
    """Service operates on an external repo_root without changing process cwd."""
    repo = _make_external_repo(tmp_path)
    store.init_db(repo_root=repo)
    conn = store._get_conn(repo_root=repo)
    conn.execute("INSERT INTO files (filepath) VALUES ('big.py')")
    fid = conn.execute("SELECT id FROM files WHERE filepath = 'big.py'").fetchone()["id"]
    conn.execute(
        "INSERT INTO questions (file_id, file_path, question_text, choices, expected_answer, created_at) "
        "VALUES (?, 'big.py', 'Branch Q?', ?, 'A', '2026-01-01 12:00:00')",
        (fid, json.dumps(["A", "B", "C", "D"])),
    )
    conn.commit()
    conn.close()

    qs = service.select_quiz_questions(n=5, since="main", repo_root=repo)
    assert len(qs) == 1
    assert qs[0]["file_path"] == "big.py"
    assert qs[0]["question_text"] == "Branch Q?"
    assert "expected_answer" not in qs[0]


# --- record_quiz_answer ---


def test_record_quiz_answer_case_insensitive_and_golden():
    [qid] = _insert_questions("mod.py", n=1)
    res = service.record_quiz_answer(qid, "A", accept=True, respondent="agent/test")
    assert res["question_id"] == qid
    assert res["file_path"] == "mod.py"
    assert res["correct"] is True
    assert res["golden"] is True
    assert res["expected_answer"] == "A"
    assert res["status"] == "golden"
    assert "explanation" in res

    attempts = store.get_attempts(question_id=qid)
    assert len(attempts) == 1
    assert attempts[0]["respondent"] == "agent/test"
    assert attempts[0]["correct"] == 1


def test_record_quiz_answer_wrong_with_accept_is_not_golden():
    [qid] = _insert_questions("mod.py", n=1)
    res = service.record_quiz_answer(qid, "B", accept=True)
    assert res["correct"] is False
    assert res["golden"] is False
    assert res["status"] == "good"


def test_record_quiz_answer_reject_flags_bad():
    [qid] = _insert_questions("mod.py", n=1)
    res = service.record_quiz_answer(qid, "a", reject=True, quality_note="ambiguous")
    assert res["correct"] is True
    assert res["golden"] is False
    assert res["status"] == "rejected"

    q = store.get_question(qid)
    assert q["quality_flag"] == "bad"
    assert q["quality_note"] == "ambiguous"


def test_record_quiz_answer_revalidation_transitions():
    ids = _insert_questions("rev.py", n=3)
    conn = store._get_conn()
    for qid in ids:
        conn.execute(
            "UPDATE questions SET golden = TRUE, stale = TRUE, pending_revalidation = TRUE "
            "WHERE id = ?",
            (qid,),
        )
    conn.commit()
    conn.close()

    # 1. Correct + accept -> reinstated
    r1 = service.record_quiz_answer(ids[0], "a", accept=True)
    assert r1["correct"] is True
    assert r1["golden"] is True
    assert r1["status"] == "revalidated"
    q1 = store.get_question(ids[0])
    assert (q1["stale"], q1["golden"], q1["pending_revalidation"]) == (0, 1, 0)

    # 2. Correct + reject -> retired
    r2 = service.record_quiz_answer(ids[1], "a", reject=True)
    assert r2["correct"] is True
    assert r2["golden"] is False
    assert r2["status"] == "retired"
    q2 = store.get_question(ids[1])
    assert (q2["stale"], q2["golden"], q2["pending_revalidation"]) == (1, 0, 0)

    # 3. Wrong -> retired automatically
    r3 = service.record_quiz_answer(ids[2], "d")
    assert r3["correct"] is False
    assert r3["golden"] is False
    assert r3["status"] == "retired"
    q3 = store.get_question(ids[2])
    assert (q3["stale"], q3["golden"], q3["pending_revalidation"]) == (1, 0, 0)


def test_record_quiz_answer_validation_errors():
    [qid] = _insert_questions("err.py", n=1)
    with pytest.raises(ValueError, match="both accept and reject"):
        service.record_quiz_answer(qid, "a", accept=True, reject=True)
    with pytest.raises(ValueError, match="Invalid choice"):
        service.record_quiz_answer(qid, "z")
    with pytest.raises(LookupError, match="not found"):
        service.record_quiz_answer(999999, "a")


# --- compute_coverage ---


def test_compute_coverage_with_external_repo_root(tmp_path):
    repo = _make_external_repo(tmp_path)
    store.init_db(repo_root=repo)

    # Insert one old golden for small.py and one old golden for big.py
    conn = store._get_conn(repo_root=repo)
    for fname in ("small.py", "big.py"):
        conn.execute("INSERT INTO files (filepath) VALUES (?)", (fname,))
        fid = conn.execute("SELECT id FROM files WHERE filepath = ?", (fname,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO questions (file_id, file_path, question_text, choices, expected_answer, golden, created_at) "
            "VALUES (?, ?, 'Q?', ?, 'A', TRUE, '2025-12-31 00:00:00')",
            (fid, fname, json.dumps(["A", "B", "C", "D"])),
        )
    conn.commit()
    conn.close()

    report = service.compute_coverage(since="main", min_goldens=1, repo_root=repo)
    assert report["passed"] is False
    assert report["large_files"] == ["big.py"]
    assert report["needs_review"] == ["big.py"]
    assert report["summary"]["total"] == 2
    assert report["summary"]["covered"] == 1
    assert report["summary"]["not_started"] == 1

    # Unknown ref raises UnknownGitRefError, never typer.Exit
    with pytest.raises(UnknownGitRefError):
        service.compute_coverage(since="no-such-ref", repo_root=repo)


# --- CLI: shikhu quiz --json ---


def test_cli_quiz_json_outputs_questions_without_expected_answer():
    ids = _insert_questions("alpha.py", n=2)
    result = runner.invoke(app, ["quiz", "--file", "alpha.py", "--n", "2", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert isinstance(data, list)
    assert len(data) == 2
    assert {q["id"] for q in data} == set(ids)
    for item in data:
        assert set(item.keys()) == {"id", "file_path", "question_text", "choices"}
        assert "expected_answer" not in item


def test_cli_quiz_json_empty_returns_empty_list():
    result = runner.invoke(app, ["quiz", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


# --- CLI: shikhu answer ---


def test_cli_answer_grades_and_accepts():
    [qid] = _insert_questions("beta.py", n=1)
    result = runner.invoke(
        app, ["answer", str(qid), "A", "--accept", "--respondent", "cli-bot"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data == {
        "question_id": qid,
        "file_path": "beta.py",
        "correct": True,
        "golden": True,
        "expected_answer": "A",
    }
    attempts = store.get_attempts(question_id=qid)
    assert len(attempts) == 1
    assert attempts[0]["respondent"] == "cli-bot"


def test_cli_answer_reject_and_conflicts():
    [qid] = _insert_questions("beta.py", n=1)

    conflict = runner.invoke(app, ["answer", str(qid), "a", "--accept", "--reject"])
    assert conflict.exit_code == 2

    bad_choice = runner.invoke(app, ["answer", str(qid), "z"])
    assert bad_choice.exit_code == 2

    missing = runner.invoke(app, ["answer", "999999", "a"])
    assert missing.exit_code == 2

    rejected = runner.invoke(app, ["answer", str(qid), "b", "--reject"])
    assert rejected.exit_code == 0, rejected.output
    data = json.loads(rejected.output)
    assert data["correct"] is False
    assert data["golden"] is False
    assert store.get_question(qid)["quality_flag"] == "bad"


# --- CLI: Case-insensitive Prompt.ask ---


def test_cli_quiz_uppercase_prompts():
    """Uppercase A/B/C/D, G/B/S, and Y/N are accepted by shikhu quiz."""
    ids = _insert_questions("case.py", n=2)
    # Q1: uppercase A (correct), G (good), Y (golden)
    # Q2: uppercase B (wrong), B (bad), note
    result = runner.invoke(
        app,
        ["quiz", "--file", "case.py", "--n", "2"],
        input="A\nG\nY\nB\nB\ntoo vague\n",
    )
    assert result.exit_code == 0, result.output
    q0 = store.get_question(ids[0])
    q1 = store.get_question(ids[1])
    graded = {q0["quality_flag"]: q0, q1["quality_flag"]: q1}
    assert "good" in graded and "bad" in graded
    assert graded["good"]["graded_correct"] == 1
    assert graded["good"]["golden"] == 1
    assert graded["bad"]["graded_correct"] == 0
    assert graded["bad"]["quality_note"] == "too vague"
