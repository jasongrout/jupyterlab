"""List the jobs of the UI Tests workflow."""
# Copyright (c) Jupyter Development Team.
# Distributed under the terms of the Modified BSD License.

import json
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, kw_only=True)
class Suite:
    """A Playwright project and the jobs that run it."""

    project: str
    shards: int
    # Name of the suite in the job name, if not the project
    suite: str | None = None
    browser: str = "chromium"
    optional_dependencies: str | None = None
    # A pull request that changes a file in these folders runs the suite with the main ones
    folders: tuple[str, ...] = ()


SUITES = [
    Suite(project="jupyterlab", shards=6),
    Suite(project="jupyterlab-firefox", suite="jupyterlab", shards=6, browser="firefox"),
    Suite(project="galata", shards=2, folders=("galata/src/", "galata/test/galata/")),
    Suite(project="documentation", shards=2, optional_dependencies="docs-screenshots"),
    Suite(project="csp", shards=1, folders=("galata/test/csp/",)),
    Suite(project="memory-leak", shards=2, folders=("galata/test/memory-leak/",)),
]
# The folders of the Example Tests job
EXAMPLES_FOLDERS = ("examples/",)

# A repository that saves runner time runs the main jobs for a pull request, and
# the others only when asked to or when the pull request changes them. Firefox
# repeats the tests of Chromium without comparing snapshots, and the other
# projects rarely fail on their own.
MAIN_PROJECTS = ["jupyterlab", "documentation"]


def selected(
    selection: str, project: str, folders: tuple[str, ...], changed_files: list[str]
) -> bool:
    """Return whether the selection runs the jobs of a project."""
    if selection == "all":
        return True
    main = project in MAIN_PROJECTS or any(file.startswith(folders) for file in changed_files)
    return main if selection == "main" else not main


def job(suite: Suite, name: str, shard: int, shards: int) -> dict[str, str | int]:
    """Return the matrix entry of a job of a suite."""
    entry: dict[str, str | int] = {
        "browser": suite.browser,
        "project": suite.project,
        "suite": name,
        "shard": shard,
        "shards": shards,
    }
    if suite.optional_dependencies:
        entry["optional_dependencies"] = suite.optional_dependencies
    return entry


def cache_jobs() -> list[dict[str, str | int]]:
    """Return one job per browser and optional dependencies that a pull request tests.

    These jobs only fill the caches that the jobs of pull requests restore.
    """
    result: list[dict[str, str | int]] = []
    keys = set()
    for suite in SUITES:
        key = (suite.browser, suite.optional_dependencies)
        if key in keys or not (suite.project in MAIN_PROJECTS or suite.folders):
            continue
        keys.add(key)
        result.append(job(suite, f"{suite.suite or suite.project} caches", 1, 1))
    return result


def jobs(selection: str, changed_files: list[str]) -> list[dict[str, str | int]]:
    """Return the matrix entries of the selected jobs."""
    if selection == "cache":
        return cache_jobs()
    return [
        job(suite, suite.suite or suite.project, shard, suite.shards)
        for suite in SUITES
        if selected(selection, suite.project, suite.folders, changed_files)
        for shard in range(1, suite.shards + 1)
    ]


if __name__ == "__main__":
    # The second argument lists the files that a pull request changes, if any
    selection, changed_list = sys.argv[1:]
    if selection not in ("all", "main", "skipped", "cache"):
        sys.exit(f"Unknown selection: {selection}")
    changed_path = Path(changed_list)
    changed = changed_path.read_text().splitlines() if changed_path.exists() else []
    examples = selection == "cache" or selected(selection, "examples", EXAMPLES_FOLDERS, changed)
    sys.stdout.write(f"matrix={json.dumps(jobs(selection, changed))}\n")
    sys.stdout.write(f"examples={json.dumps(examples)}\n")
