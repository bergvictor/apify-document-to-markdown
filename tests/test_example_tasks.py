"""The example task inputs in examples/tasks stay valid: each parses with the Actor's own input rules, and a page
range in an example selects pages."""

import json
from pathlib import Path

import pytest

from src.main import parse_input
from src.page_range import select_pages

TASKS = sorted((Path(__file__).resolve().parent.parent / "examples" / "tasks").glob("*.json"))


def test_there_are_example_tasks() -> None:
    assert 1 <= len(TASKS) <= 10  # Apify shows up to 10 example tasks per Actor


@pytest.mark.parametrize("path", TASKS, ids=lambda p: p.stem)
def test_example_task_is_a_valid_input(path: Path) -> None:
    task = json.loads(path.read_text(encoding="utf-8"))
    assert set(task) == {"title", "description", "input"}
    assert 3 <= len(task["title"]) <= 63 and 40 <= len(task["description"]) <= 400
    cfg = parse_input(task["input"])
    assert cfg.urls and cfg.warnings == []
    assert all(url.startswith("https://") for url in cfg.urls)
    if cfg.page_ranges:
        selected, warnings = select_pages(cfg.max_pages * 10, cfg.page_ranges, cfg.max_pages)
        assert selected and warnings == []
