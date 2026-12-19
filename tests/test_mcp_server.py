"""Tests for the Shikhu MCP server and MCP App UI bridge."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("mcp")

import shikhu.store as store  # noqa: E402
from shikhu.mcp_server import APP_MIME_TYPE, APP_URI, create_server  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def _payload(call_result) -> dict:
    """Extract structuredContent (or JSON text fallback) from a CallToolResult."""
    if getattr(call_result, "structured_content", None) is not None:
        return call_result.structured_content
    if getattr(call_result, "structuredContent", None) is not None:
        return call_result.structuredContent
    return json.loads(call_result.content[0].text)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _make_repo_with_question(tmp_path: Path) -> tuple[Path, int]:
    """Create a minimal git repo with one tracked file and one unasked question."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    src = repo / "app.py"
    src.write_text("def add(a, b):\n    return a + b\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "checkout", "-q", "-b", "feat")
    src.write_text("def add(a, b):\n    return a + b + 1\n")
    _git(repo, "commit", "-q", "-am", "bump")

    store.init_db(repo_root=repo)
    conn = store._get_conn(repo_root=repo)
    conn.execute("INSERT INTO files (filepath) VALUES ('app.py')")
    fid = conn.execute("SELECT id FROM files WHERE filepath = 'app.py'").fetchone()["id"]
    cur = conn.execute(
        "INSERT INTO questions "
        "(file_id, file_path, question_text, choices, expected_answer, created_at) "
        "VALUES (?, 'app.py', ?, ?, '4', CURRENT_TIMESTAMP)",
        (fid, "What does add(1, 2) return now?", json.dumps(["3", "4", "5", "None"])),
    )
    qid = cur.lastrowid
    conn.commit()
    conn.close()
    return repo, qid


def test_resource_registration_and_html():
    server = create_server()
    resources = _run(server.list_resources())
    by_uri = {str(r.uri): r for r in resources}
    assert APP_URI in by_uri

    res = by_uri[APP_URI]
    assert res.mime_type == APP_MIME_TYPE
    assert res.meta["ui"]["prefersBorder"] is False
    assert "https://fonts.googleapis.com" in res.meta["ui"]["csp"]["resourceDomains"]

    contents = list(_run(server.read_resource(APP_URI)))
    assert len(contents) == 1
    assert "<!doctype html>" in contents[0].content.lower()
    assert "shikhu" in contents[0].content.lower()


def test_resource_env_override(tmp_path, monkeypatch):
    custom = tmp_path / "custom.html"
    custom.write_text("<html><body>custom-preview</body></html>", encoding="utf-8")
    monkeypatch.setenv("SHIKHU_APP_HTML", str(custom))

    server = create_server()
    contents = list(_run(server.read_resource(APP_URI)))
    assert contents[0].content == "<html><body>custom-preview</body></html>"


def test_tool_metadata_and_visibility():
    server = create_server()
    tools = {t.name: t for t in _run(server.list_tools())}

    assert set(tools) == {
        "open_shikhu",
        "quiz_inline",
        "app_get_state",
        "app_submit_answer",
        "app_read_file",
    }

    open_meta = tools["open_shikhu"].meta
    assert open_meta["ui"]["resourceUri"] == APP_URI
    entrypoints = open_meta["com.google.antigravity/ui"]["entrypoints"]
    assert entrypoints == [{"type": "aux_pane", "title": "Shikhu", "hideFloatingComposer": True}]

    inline_meta = tools["quiz_inline"].meta
    assert inline_meta["ui"]["resourceUri"] == APP_URI
    assert "com.google.antigravity/ui" not in inline_meta

    for app_tool in ("app_get_state", "app_submit_answer", "app_read_file"):
        assert tools[app_tool].meta["ui"]["visibility"] == ["app"]


def test_open_and_state_never_leak_expected_answer(tmp_path):
    repo, qid = _make_repo_with_question(tmp_path)
    server = create_server()

    for tool_name in ("open_shikhu", "quiz_inline", "app_get_state"):
        res = _run(server.call_tool(tool_name, {"repo_root": str(repo), "since": "main"}))
        data = _payload(res)
        assert data["since"] == "main"
        assert len(data["questions"]) == 1
        q = data["questions"][0]
        assert q["id"] == qid
        assert "expected_answer" not in q
        assert q["abs_path"] == str((repo / "app.py").resolve())
        assert "expected_answer" not in json.dumps(data)


def test_open_shikhu_falls_back_when_main_ref_missing(tmp_path, monkeypatch):
    """Entrypoint launches pass {}; missing `main` ref must fall back to repo-wide scope."""
    repo = tmp_path / "plain_dir"
    repo.mkdir()
    (repo / "demo.py").write_text("x = 1\n")
    monkeypatch.chdir(repo)

    server = create_server()
    res = _run(server.call_tool("open_shikhu", {}))
    data = _payload(res)
    assert data["since"] is None
    assert data["repo_root"] == str(repo.resolve())


def test_app_submit_answer_grades_promotes_and_updates_coverage(tmp_path):
    repo, qid = _make_repo_with_question(tmp_path)
    server = create_server()

    before = _payload(
        _run(server.call_tool("app_get_state", {"repo_root": str(repo), "since": "main"}))
    )
    assert before["coverage"]["passed"] is False
    assert before["coverage"]["min_goldens"] == 1
    assert before["coverage"]["summary"]["covered"] == 0

    # Choice B is "4" (correct) and accept=True promotes it to golden.
    submitted = _payload(
        _run(
            server.call_tool(
                "app_submit_answer",
                {
                    "question_id": qid,
                    "choice": "b",
                    "accept": True,
                    "repo_root": str(repo),
                    "since": "main",
                },
            )
        )
    )
    assert submitted["result"]["correct"] is True
    assert submitted["result"]["golden"] is True
    assert submitted["result"]["status"] == "golden"
    assert submitted["coverage"]["passed"] is True
    assert submitted["coverage"]["summary"]["covered"] == 1
    assert submitted["questions"] == []


def test_app_submit_answer_persists_rejection_note(tmp_path):
    repo, qid = _make_repo_with_question(tmp_path)
    server = create_server()

    submitted = _payload(
        _run(
            server.call_tool(
                "app_submit_answer",
                {
                    "question_id": qid,
                    "choice": "a",
                    "reject": True,
                    "quality_note": "Too vague — specify input types",
                    "repo_root": str(repo),
                    "since": "main",
                },
            )
        )
    )
    assert submitted["result"]["status"] == "rejected"

    q = store.get_question(qid, repo_root=repo)
    assert q["quality_flag"] == "bad"
    assert q["quality_note"] == "Too vague — specify input types"


def test_app_read_file_and_path_containment(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")

    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret\n", encoding="utf-8")
    escape_link = repo / "escape.txt"
    os.symlink(outside, escape_link)

    server = create_server()

    ok = _payload(
        _run(
            server.call_tool(
                "app_read_file",
                {"file_path": "mod.py", "repo_root": str(repo), "line_start": 2, "line_end": 3},
            )
        )
    )
    assert ok["file_path"] == "mod.py"
    assert ok["abs_path"] == str((repo / "mod.py").resolve())
    assert ok["content"] == "line2\nline3\n"
    assert ok["total_lines"] == 4
    assert ok["line_start"] == 2
    assert ok["line_end"] == 3

    for bad_path in ("../secret.txt", str(outside), "escape.txt"):
        with pytest.raises(Exception, match="escapes repository root"):
            _run(
                server.call_tool(
                    "app_read_file",
                    {"file_path": bad_path, "repo_root": str(repo)},
                )
            )
