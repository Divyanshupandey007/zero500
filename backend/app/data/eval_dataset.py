"""Loader for Zero500's versioned multi-slice golden evaluation dataset.

Reads ``backend/evals/dataset.json`` and converts embedded incidents into
validated ``IncidentDetail`` Pydantic models. Also preserves ``EVAL_GROUND_TRUTH``
as a module-level constant for backwards compatibility.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from app.models.incident import IncidentDetail

DATASET_PATH = Path(__file__).resolve().parents[2] / "evals" / "dataset.json"

EvalSlice = Literal["standard", "confusable", "out_of_kb", "adversarial"]
EvalMode = Literal["quick", "full"]


def load_raw_dataset(path: Path | None = None) -> dict[str, Any]:
    target = path or DATASET_PATH
    with target.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_eval_cases(
    *,
    mode: EvalMode = "full",
    slices: list[str] | None = None,
    path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return golden evaluation cases with parsed ``IncidentDetail`` objects."""
    raw = load_raw_dataset(path)
    cases: list[dict[str, Any]] = []
    allowed_slices = set(slices) if slices else None

    for item in raw.get("cases", []):
        if mode == "quick" and not item.get("quick_suite", False):
            continue
        if allowed_slices is not None and item.get("slice") not in allowed_slices:
            continue
        enriched = dict(item)
        enriched["incident_detail"] = IncidentDetail.model_validate(item["incident"])
        cases.append(enriched)
    return cases


# Backwards-compatible ground-truth list (original 3 incidents first)
EVAL_GROUND_TRUTH: list[dict[str, Any]] = load_eval_cases(mode="full")
