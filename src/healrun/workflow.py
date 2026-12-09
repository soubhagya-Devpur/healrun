"""Load and validate a workflow YAML file, failing fast with actionable errors."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import ValidationError

from .models import Workflow

DEFAULT_BASE_URL = "https://www.saucedemo.com"
BASE_URL_ENV = "HEALRUN_BASE_URL"


class WorkflowParseError(ValueError):
    """Raised when a workflow file is missing, unreadable or invalid."""


def load_workflow(path: str | Path, base_url: str | None = None) -> Workflow:
    """Read ``path`` and return a validated :class:`Workflow`.

    Precedence for the base URL: explicit argument, YAML ``base_url``,
    ``HEALRUN_BASE_URL``, then the public Sauce Demo site.
    """
    workflow_path = Path(path)
    if not workflow_path.is_file():
        raise WorkflowParseError(f"workflow file not found: {workflow_path}")

    try:
        raw = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise WorkflowParseError(f"invalid YAML in {workflow_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise WorkflowParseError(
            f"workflow {workflow_path} must be a YAML mapping, got {type(raw).__name__}"
        )

    if base_url:
        raw["base_url"] = base_url
    elif not raw.get("base_url"):
        raw["base_url"] = os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL

    try:
        return Workflow.model_validate(raw)
    except ValidationError as exc:
        raise WorkflowParseError(f"invalid workflow {workflow_path}:\n{exc}") from exc
