"""shikhu answer — non-interactively grade a quiz question and output JSON."""

import json

import typer

from shikhu import service


def answer(
    question_id: int = typer.Argument(..., help="Question ID to answer."),
    choice: str = typer.Argument(..., help="Chosen option letter (a-d)."),
    accept: bool = typer.Option(
        False,
        "--accept",
        help="Mark question as good (and golden if correct, or reinstate if re-validating).",
    ),
    reject: bool = typer.Option(
        False,
        "--reject",
        help="Flag question as bad (or retire if re-validating).",
    ),
    respondent: str | None = typer.Option(
        None,
        "--respondent",
        help="Respondent identifier recorded in attempts (defaults to 'human').",
    ),
):
    """Answer a quiz question non-interactively and print the result as JSON."""
    if accept and reject:
        typer.echo("Error: Use --accept or --reject, not both.", err=True)
        raise typer.Exit(code=2)

    try:
        result = service.record_quiz_answer(
            question_id,
            choice,
            accept=accept,
            reject=reject,
            respondent=respondent,
        )
    except (ValueError, LookupError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from None

    payload = {
        "question_id": result["question_id"],
        "file_path": result["file_path"],
        "correct": result["correct"],
        "golden": result["golden"],
        "expected_answer": result["expected_answer"],
    }
    typer.echo(json.dumps(payload))
