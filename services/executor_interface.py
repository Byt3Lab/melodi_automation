import abc
import asyncio
import json
import logging
from typing import Any, Dict

logger = logging.getLogger("melodi_automation.executor")


def _to_json_safe(data: Any) -> Any:
    """Garantit un payload strictement sérialisable JSON pour TaskManager."""
    try:
        return json.loads(json.dumps(data, default=str))
    except Exception:
        return {}


class AutomationExecutor(abc.ABC):
    """
    Interface pour l'exécution d'un workflow.
    Permet d'alterner entre exécution asynchrone in-process et worker TaskManager.
    """

    @abc.abstractmethod
    async def run(self, execution_engine: Any, workflow: Any, context: Dict[str, Any], app: Any) -> Any:
        pass


class AsyncInternalExecutor(AutomationExecutor):
    """
    Exécuteur asynchrone interne (fallback si TaskManager indisponible).
    Lance la tâche de manière non-bloquante via asyncio.create_task.
    """

    def __init__(self):
        self._running_tasks = set()

    async def run(self, execution_engine: Any, workflow: Any, context: Dict[str, Any], app: Any) -> Any:
        coro = execution_engine.execute(workflow, context, app)
        task = asyncio.create_task(coro)
        self._running_tasks.add(task)
        task.add_done_callback(self._running_tasks.discard)
        return task


class TaskManagerExecutor(AutomationExecutor):
    """
    Exécuteur recommandé basé sur ``app.task_manager``.
    Délègue l'exécution du workflow à la file asynchrone (interne ou Redis/Taskiq)
    en ne passant que ``workflow_id`` et le contexte sérialisé JSON.
    """

    def __init__(self):
        self._fallback = AsyncInternalExecutor()

    async def run(self, execution_engine: Any, workflow: Any, context: Dict[str, Any], app: Any) -> Any:
        task_manager = getattr(app, "task_manager", None) if app is not None else None
        dispatch_fn = getattr(task_manager, "dispatch", None) if task_manager is not None else None
        workflow_id = getattr(workflow, "id", None)

        if dispatch_fn is not None and workflow_id is not None:
            try:
                safe_context = _to_json_safe(context or {})
                return await dispatch_fn(
                    "melodi_automation.execute_workflow",
                    workflow_id=str(workflow_id),
                    context=safe_context,
                )
            except Exception as exc:
                logger.warning(
                    "[melodi_automation] Dispatch TaskManager échoué pour workflow=%s (%s), fallback in-process.",
                    workflow_id,
                    exc,
                )

        return await self._fallback.run(execution_engine, workflow, context, app)
