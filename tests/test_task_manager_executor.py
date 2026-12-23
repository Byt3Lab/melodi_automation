import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from modules.melodi_automation.services.executor_interface import TaskManagerExecutor
from modules.melodi_automation.tasks.automation_tasks import register_automation_tasks
from core.tasks.registry import TaskRegistry


class TestAutomationTaskManager(unittest.IsolatedAsyncioTestCase):
    async def test_executor_dispatches_to_task_manager(self):
        app = SimpleNamespace()
        app.task_manager = MagicMock()
        app.task_manager.dispatch = AsyncMock(return_value="task_auto_1")

        workflow = SimpleNamespace(id="wf-123", name="Test WF")
        executor = TaskManagerExecutor()
        res = await executor.run(MagicMock(), workflow, {"payload": {"ok": True}}, app)

        self.assertEqual(res, "task_auto_1")
        app.task_manager.dispatch.assert_awaited_once_with(
            "melodi_automation.execute_workflow",
            workflow_id="wf-123",
            context={"payload": {"ok": True}},
        )

    async def test_register_and_execute_workflow_task(self):
        fake_wf = SimpleNamespace(id="wf-99", name="Demo")
        fake_session = MagicMock()
        fake_cm = MagicMock()
        fake_cm.__aenter__ = AsyncMock(return_value=fake_session)
        fake_cm.__aexit__ = AsyncMock(return_value=None)

        fake_app = SimpleNamespace(db=MagicMock(get_session=MagicMock(return_value=fake_cm)))
        fake_module = SimpleNamespace(app=fake_app)

        register_automation_tasks(fake_module)
        task_def = TaskRegistry.get_instance().get("melodi_automation.execute_workflow")
        self.assertIsNotNone(task_def)

        with patch(
            "modules.melodi_automation.repositories.workflow_repository.WorkflowRepository.get_workflow_by_id",
            new=AsyncMock(return_value=fake_wf),
        ), patch(
            "modules.melodi_automation.services.execution_engine.ExecutionEngine.execute",
            new=AsyncMock(return_value={"status": "success", "execution_id": "exec-1"}),
        ) as mock_exec:
            result = await task_def.func(workflow_id="wf-99", context={"payload": {"x": 1}})
            self.assertEqual(result["status"], "success")
            mock_exec.assert_awaited_once_with(fake_wf, {"payload": {"x": 1}}, fake_app)


if __name__ == "__main__":
    unittest.main()
