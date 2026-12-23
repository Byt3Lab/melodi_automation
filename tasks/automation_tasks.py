from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from core.tasks.registry import task

logger = logging.getLogger("melodi_automation.tasks")


def register_automation_tasks(module: Any) -> None:
    """Enregistre les tâches de fond de melodi_automation dans le TaskRegistry global."""

    @task("melodi_automation.execute_workflow", module="melodi_automation")
    async def execute_workflow_task(workflow_id: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Exécute un workflow d'automatisation depuis un worker TaskManager."""
        from ..repositories.workflow_repository import WorkflowRepository
        from ..services.execution_engine import ExecutionEngine

        app = getattr(module, "app", None)
        if app is None or not hasattr(app, "db"):
            logger.error("[melodi_automation.tasks] Application/DB indisponible pour workflow_id=%s", workflow_id)
            return {"status": "error", "error": "Application DB unavailable", "workflow_id": workflow_id}

        async with app.db.get_session() as session:
            workflow = await WorkflowRepository.get_workflow_by_id(session, str(workflow_id))

        if not workflow:
            logger.warning("[melodi_automation.tasks] Workflow introuvable : %s", workflow_id)
            return {"status": "error", "error": f"Workflow {workflow_id} not found", "workflow_id": workflow_id}

        return await ExecutionEngine.execute(workflow, dict(context or {}), app)
