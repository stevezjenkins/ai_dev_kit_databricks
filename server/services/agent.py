"""Agent service — thin shim that re-exports stream_agent_response from lm_studio_agent.

The router and services/__init__.py both import:
  - stream_agent_response (from lm_studio_agent via re-export)
  - get_project_directory   (defined here, used by config router)
"""

import logging
from pathlib import Path
from typing import AsyncIterator

from .backup_manager import ensure_project_directory as _ensure_project_directory
from .lm_studio_agent import stream_agent_response  # noqa: F401 — re-exported for router

logger = logging.getLogger(__name__)


def get_project_directory(project_id: str) -> Path:
    """Get the directory path for a project.

    If the directory doesn't exist, attempts to restore from backup.
    If no backup exists, creates an empty directory.

    Args:
        project_id: The project UUID

    Returns:
        Path to the project directory
    """
    return _ensure_project_directory(project_id)
