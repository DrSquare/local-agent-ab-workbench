"""Shared pytest options. deepeval tests are opt-in because importing deepeval is slow."""

from __future__ import annotations

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--deepeval",
        action="store_true",
        default=False,
        help="Run tests that import deepeval (needs the eval extra; the import can take minutes).",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "deepeval: imports deepeval; run with --deepeval")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--deepeval"):
        return
    skip = pytest.mark.skip(reason="imports deepeval; run with --deepeval")
    for item in items:
        if "deepeval" in item.keywords:
            item.add_marker(skip)
