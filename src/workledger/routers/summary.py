"""Project summary endpoint for assistants."""
from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, HTTPException

from ..config import settings
from ..db import get_connection
from ..services import summary

router = APIRouter(tags=["summary"])


def _conn():
    return get_connection(settings.db_path)


@router.get("/summary/project")
def get_project_summary(key: str, window: str = "7d", scope: Literal["all", "mine"] = "mine",
                        as_of: date | None = None):
    """Read a project summary, defaulting to my tickets and PRs.
    window: 'week' (Monday-Sunday) or rolling 'Nd' days; inventory is current stock,
    counts is an alias for inventory. completed_in_window includes observed Jira
    completions in local report time, even after a ticket reopens.
    """
    try:
        return summary.project_summary(_conn(), key, window, scope, as_of)
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
