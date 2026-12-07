import unittest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime
from decimal import Decimal

from core.utils.hook_manager import HookManager
from modules.melodi_automation.models.automation_models import (
    WorkflowModel,
    ExecutionModel,
    ExecutionLogModel,
    ExecutionStatus,
)
from modules.melodi_automation.services.condition_engine import ConditionEngine
from modules.melodi_automation.services.action_registry_service import ActionRegistryService
from modules.melodi_automation.services.execution_engine import ExecutionEngine
from modules.melodi_automation.services.automation_service import AutomationService
from modules.melodi_automation.services.executor_interface import AsyncInternalExecutor
from modules.melodi_automation.nodes.builtin.integration_nodes import HttpRequestNode
from modules.melodi_automation.nodes.builtin.trigger_nodes import WebhookTriggerNode
from modules.melodi_automation.services.payload_validator import PayloadValidator


class InMemoryAsyncSession:
    """Session asynchrone légère en mémoire pour tester les repositories et l'engine sans PostgreSQL."""

    def __init__(self, db_store):
        self.db_store = db_store
        self._new_objects = []

    def add(self, obj):
        if not hasattr(obj, "id") or obj.id is None:
            table_name = getattr(obj, "__tablename__", type(obj).__name__)
            self.db_store["_sequences"].setdefault(table_name, 1)
            obj.id = self.db_store["_sequences"][table_name]
            self.db_store["_sequences"][table_name] += 1
        self._new_objects.append(obj)

    async def flush(self):
        for obj in self._new_objects:
            table = self.db_store["tables"].setdefault(type(obj), {})
            table[obj.id] = obj
        self._new_objects.clear()

    async def commit(self):
        await self.flush()

    async def delete(self, obj):
        table = self.db_store["tables"].get(type(obj), {})
        table.pop(obj.id, None)

    async def execute(self, stmt):
        mock_result = MagicMock()
        stmt_str = str(stmt)
        for model_cls, table in self.db_store["tables"].items():
            if model_cls.__name__ in stmt_str or getattr(model_cls, "__tablename__", "xyz") in stmt_str:
                items = list(table.values())
                mock_result.scalars = MagicMock(return_value=MagicMock(all=lambda it=items: it))
                mock_result.scalar_one_or_none = MagicMock(side_effect=lambda it=items: it[0] if it else None)
                mock_result.scalar = MagicMock(return_value=len(items))
                return mock_result
        mock_result.scalars = MagicMock(return_value=MagicMock(all=lambda: []))
        mock_result.scalar = MagicMock(return_value=0)
        mock_result.scalar_one_or_none = MagicMock(return_value=None)
        return mock_result

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


class MockApp:
    """Mock léger de l'Application MELODI avec HookManager et base en mémoire."""

    def __init__(self):
        self.hook_manager = HookManager()
        self.db_store = {
            "_sequences": {},
            "tables": {
                WorkflowModel: {},
                ExecutionModel: {},
                ExecutionLogModel: {},
            },
        }

        class MockDB:
            def __init__(inner_self, store):
                inner_self.store = store

            def get_session(inner_self):
                return InMemoryAsyncSession(inner_self.store)

        self.db = MockDB(self.db_store)


class TestConditionEngine(unittest.TestCase):
    """1. Tests du moteur de conditions : Opérateurs, Logique AND/OR/NOT, Sécurité."""

    def setUp(self):
        self.context = {
            "order": {
                "id": 101,
                "total": 500000,
                "currency": "XAF",
                "customer": {
                    "type": "company",
                    "tags": ["vip", "b2b"],
                },
                "empty_notes": "",
                "null_discount": None,
            },
            "payload": {
                "status": "confirmed",
                "score": 85.5,
            },
        }

    def test_numeric_comparisons(self):
        # == et !=
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": "==", "value": 500000}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": "==", "value": "500000"}, self.context))
        self.assertFalse(ConditionEngine.evaluate({"field": "order.total", "operator": "!=", "value": 500000}, self.context))

        # >= et >
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": ">=", "value": 500000}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": ">=", "value": 100000}, self.context))
        self.assertFalse(ConditionEngine.evaluate({"field": "order.total", "operator": ">", "value": 500000}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": ">", "value": 499999}, self.context))

        # <= et <
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": "<=", "value": 500000}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": "<=", "value": 600000}, self.context))
        self.assertFalse(ConditionEngine.evaluate({"field": "order.total", "operator": "<", "value": 500000}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": "<", "value": 500001}, self.context))

    def test_string_and_collection_operators(self):
        # contains / not_contains
        self.assertTrue(ConditionEngine.evaluate({"field": "order.customer.tags", "operator": "contains", "value": "vip"}, self.context))
        self.assertFalse(ConditionEngine.evaluate({"field": "order.customer.tags", "operator": "contains", "value": "guest"}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.customer.tags", "operator": "not_contains", "value": "guest"}, self.context))

        # in / not_in
        self.assertTrue(ConditionEngine.evaluate({"field": "order.currency", "operator": "in", "value": ["EUR", "USD", "XAF"]}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.currency", "operator": "not_in", "value": ["EUR", "USD"]}, self.context))

        # is_empty / is_not_empty
        self.assertTrue(ConditionEngine.evaluate({"field": "order.empty_notes", "operator": "is_empty"}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.null_discount", "operator": "is_empty"}, self.context))
        self.assertTrue(ConditionEngine.evaluate({"field": "order.total", "operator": "is_not_empty"}, self.context))

    def test_logical_combinators(self):
        # AND
        rule_and = {
            "logic": "AND",
            "rules": [
                {"field": "order.total", "operator": ">=", "value": 500000},
                {"field": "order.customer.type", "operator": "==", "value": "company"},
            ],
        }
        self.assertTrue(ConditionEngine.evaluate(rule_and, self.context))

        rule_and_fail = {
            "logic": "AND",
            "rules": [
                {"field": "order.total", "operator": ">=", "value": 500000},
                {"field": "order.customer.type", "operator": "==", "value": "individual"},
            ],
        }
        self.assertFalse(ConditionEngine.evaluate(rule_and_fail, self.context))

        # OR
        rule_or = {
            "logic": "OR",
            "rules": [
                {"field": "order.customer.type", "operator": "==", "value": "individual"},
                {"field": "order.total", "operator": ">=", "value": 100000},
            ],
        }
        self.assertTrue(ConditionEngine.evaluate(rule_or, self.context))

        # NOT
        rule_not = {
            "logic": "NOT",
            "rule": {"field": "order.customer.type", "operator": "==", "value": "individual"},
        }
        self.assertTrue(ConditionEngine.evaluate(rule_not, self.context))

    def test_multi_block_cnf_logic(self):
        """
        Vérifie la logique multi-blocs (forme normale conjonctive / CNF) :
        Chaque bloc utilise la logique interne OU (OR),
        et l'ensemble des blocs est relié par la logique ET (AND).
        (Bloc 1: Cond A OU Cond B) ET (Bloc 2: Cond C OU Cond D)
        """
        # Scénario 1: Les deux blocs sont satisfaits (Bloc 1 via Cond B, Bloc 2 via Cond D)
        multi_block_rule = {
            "logic": "AND",
            "rules": [
                {
                    "logic": "OR",
                    "rules": [
                        {"field": "order.total", "operator": ">=", "value": 1000000},  # Faux (500000 < 1000000)
                        {"field": "order.customer.type", "operator": "==", "value": "company"},  # Vrai
                    ],
                },
                {
                    "logic": "OR",
                    "rules": [
                        {"field": "order.currency", "operator": "==", "value": "USD"},  # Faux
                        {"field": "order.currency", "operator": "==", "value": "XAF"},  # Vrai
                    ],
                },
            ],
        }
        self.assertTrue(ConditionEngine.evaluate(multi_block_rule, self.context))

        # Scénario 2: Bloc 1 valide, mais Bloc 2 échoue (aucune condition vraie dans le Bloc 2)
        multi_block_fail_block2 = {
            "logic": "AND",
            "rules": [
                {
                    "logic": "OR",
                    "rules": [
                        {"field": "order.total", "operator": ">=", "value": 1000000},  # Faux
                        {"field": "order.customer.type", "operator": "==", "value": "company"},  # Vrai
                    ],
                },
                {
                    "logic": "OR",
                    "rules": [
                        {"field": "order.currency", "operator": "==", "value": "USD"},  # Faux
                        {"field": "order.currency", "operator": "==", "value": "EUR"},  # Faux
                    ],
                },
            ],
        }
        self.assertFalse(ConditionEngine.evaluate(multi_block_fail_block2, self.context))

        # Scénario 3: Bloc 1 échoue, Bloc 2 valide
        multi_block_fail_block1 = {
            "logic": "AND",
            "rules": [
                {
                    "logic": "OR",
                    "rules": [
                        {"field": "order.total", "operator": ">=", "value": 1000000},  # Faux
                        {"field": "order.customer.type", "operator": "==", "value": "individual"},  # Faux
                    ],
                },
                {
                    "logic": "OR",
                    "rules": [
                        {"field": "order.currency", "operator": "==", "value": "XAF"},  # Vrai
                    ],
                },
            ],
        }
        self.assertFalse(ConditionEngine.evaluate(multi_block_fail_block1, self.context))


    def test_security_guarantee_no_eval(self):
        """Vérifie qu'aucune injection Python / eval n'est possible."""
        malicious_rule = {
            "field": "__import__('os').system('echo hacked')",
            "operator": "==",
            "value": "hacked",
        }
        # Ne doit pas lever de syntax error ni exécuter de code, doit retourner False car le champ n'existe pas
        res = ConditionEngine.evaluate(malicious_rule, self.context)
        self.assertFalse(res)

    def test_webhook_path_resolution(self):
        """Vérifie la résolution des chemins spécifiques aux webhooks (webhook.body, body, query, headers)."""
        webhook_context = {
            "payload": {
                "webhook": {
                    "body": {"event": "payment_received", "amount": 750000, "currency": "XAF"},
                    "headers": {"content-type": "application/json", "x-signature": "sig123"},
                    "query": {"env": "production"},
                }
            }
        }
        # 1. Via webhook.body.*
        rule1 = {"field": "webhook.body.amount", "operator": ">=", "value": 500000}
        self.assertTrue(ConditionEngine.evaluate(rule1, webhook_context))

        # 2. Via body.* direct
        rule2 = {"field": "body.event", "operator": "==", "value": "payment_received"}
        self.assertTrue(ConditionEngine.evaluate(rule2, webhook_context))

        # 3. Via headers.*
        rule3 = {"field": "webhook.headers.x-signature", "operator": "is_not_empty"}
        self.assertTrue(ConditionEngine.evaluate(rule3, webhook_context))

        # 4. Multi-conditions combinées sur webhook (AND)
        multi_rule = {
            "logic": "AND",
            "rules": [
                {"field": "webhook.body.amount", "operator": ">=", "value": 500000},
                {"field": "webhook.body.currency", "operator": "==", "value": "XAF"},
                {"field": "webhook.query.env", "operator": "==", "value": "production"},
            ],
        }
        self.assertTrue(ConditionEngine.evaluate(multi_rule, webhook_context))



class TestActionRegistryService(unittest.IsolatedAsyncioTestCase):
    """2. Tests du service d'introspection des Actions et Événements."""

    async def test_action_and_event_discovery(self):
        app = MockApp()

        async def sample_action(payload: dict) -> dict:
            """Action de test d'encaissement."""
            return {"status": "ok"}

        app.hook_manager.action.register("test_mod", "process_payment", sample_action)

        actions = ActionRegistryService.get_available_actions(app)
        action_ids = [a["id"] for a in actions]
        self.assertIn("test_mod.process_payment", action_ids)

        events = ActionRegistryService.get_available_events(app)
        event_ids = [e["id"] for e in events]
        self.assertIn("commerce.order.created", event_ids)


class TestExecutionEngineAndCommerceScenario(unittest.IsolatedAsyncioTestCase):
    """3. Tests de l'ExecutionEngine, isolation des erreurs et Démonstration Commerce (Section 17)."""

    def setUp(self):
        self.app = MockApp()
        self.notification_created = False
        self.last_notification_payload = None

        # Enregistrement de l'action notification.create
        async def mock_notification_create(payload: dict) -> dict:
            self.notification_created = True
            self.last_notification_payload = payload
            return {"id": 999, "status": "sent", "recipient": payload.get("recipient", "admin")}

        self.app.hook_manager.action.register("notification", "create", mock_notification_create)

        # Création du workflow Commerce :
        # Trigger: commerce.order.created
        # Condition: order.total >= 500000
        # Action: notification.create
        self.workflow = WorkflowModel(
            name="Commerce Alert Workflow",
            description="Alerte pour les commandes >= 500000",
            active=True,
            version=1,
            trigger_module="commerce",
            trigger_event="order.created",
            nodes=[
                {
                    "id": "node_trigger",
                    "type": "core.trigger_event",
                    "name": "Order Created Event",
                    "configuration": {},
                },
                {
                    "id": "node_condition",
                    "type": "core.if_else",
                    "name": "Check order total >= 500000",
                    "configuration": {
                        "logic": "AND",
                        "rules": [{"field": "payload.order.total", "operator": ">=", "value": 500000}],
                    },
                },
                {
                    "id": "node_action",
                    "type": "core.module_action",
                    "name": "Create Notification",
                    "configuration": {
                        "module": "notification",
                        "action": "create",
                        "parameters": {
                            "title": "Commande Importante",
                            "message": "Commande {order.id} d'un montant de {order.total}",
                            "recipient": "admin",
                        },
                    },
                },
            ],
            connections=[
                {"source_node": "node_trigger", "source_output": "main", "target_node": "node_condition"},
                {"source_node": "node_condition", "source_output": "true", "target_node": "node_action"},
            ],
        )
        self.workflow.id = 1

    async def test_commerce_scenario_condition_met(self):
        """Scénario 17.A : order.total >= 500000 -> Notification exécutée avec succès."""
        context = {
            "event": {"module": "commerce", "name": "order.created"},
            "payload": {
                "order": {"id": 101, "total": 650000, "customer": "Acme Corp"},
                "password": "secret_dont_log_me",
            },
            "steps": {},
            "variables": {},
        }

        result = await ExecutionEngine.execute(self.workflow, context, self.app)

        self.assertEqual(result["status"], "success")
        self.assertTrue(self.notification_created)
        self.assertEqual(self.last_notification_payload["title"], "Commande Importante")
        self.assertEqual(self.last_notification_payload["message"], "Commande 101 d'un montant de 650000")

        # Vérification des logs
        logs = list(self.app.db_store["tables"][ExecutionLogModel].values())
        self.assertEqual(len(logs), 3)

        # Vérification du masquage des données sensibles
        action_log = next(l for l in logs if l.node_id == "node_trigger")
        self.assertEqual(action_log.output_data["password"], "********")

    async def test_commerce_scenario_condition_not_met(self):
        """Scénario 17.B : order.total < 500000 -> Notification non exécutée."""
        context = {
            "event": {"module": "commerce", "name": "order.created"},
            "payload": {
                "order": {"id": 102, "total": 250000, "customer": "Small Corp"},
            },
            "steps": {},
            "variables": {},
        }

        result = await ExecutionEngine.execute(self.workflow, context, self.app)

        self.assertEqual(result["status"], "success")
        self.assertFalse(self.notification_created)

        # Seuls le déclencheur et la condition ont été exécutés.
        logs = list(self.app.db_store["tables"][ExecutionLogModel].values())
        self.assertEqual(len(logs), 2)
        node_ids = [l.node_id for l in logs]
        self.assertIn("node_trigger", node_ids)
        self.assertIn("node_condition", node_ids)
        self.assertNotIn("node_action", node_ids)

    async def test_error_isolation(self):
        """Vérifie qu'une exception dans une action (ex: SMTP) est isolée et n'arrête pas MELODI."""
        async def failing_action(payload: dict):
            raise ConnectionError("SMTP Server unreachable: timeout")

        self.app.hook_manager.action.register("broken_mod", "send_mail", failing_action)

        failing_workflow = WorkflowModel(
            name="Failing Workflow",
            active=True,
            version=1,
            trigger_module="test",
            trigger_event="error_test",
            nodes=[
                {"id": "t1", "type": "core.trigger_event", "name": "Trigger", "configuration": {}},
                {"id": "a1", "type": "core.module_action", "name": "Broken Action", "configuration": {"module": "broken_mod", "action": "send_mail"}},
            ],
            connections=[{"source_node": "t1", "source_output": "main", "target_node": "a1"}],
        )
        failing_workflow.id = 2

        context = {"payload": {"data": "test"}, "steps": {}, "variables": {}}
        # L'appel execute ne doit PAS lever d'exception non gérée
        result = await ExecutionEngine.execute(failing_workflow, context, self.app)

        self.assertEqual(result["status"], "failed")
        self.assertIn("SMTP Server unreachable", result["error"])

        # Le log du node contient l'erreur
        logs = [l for l in self.app.db_store["tables"][ExecutionLogModel].values() if l.workflow_id == 2]
        action_log = next(l for l in logs if l.node_id == "a1")
        self.assertEqual(action_log.status, ExecutionStatus.FAILED)
        self.assertIn("SMTP Server unreachable", action_log.error)

    async def test_outbound_webhook_node_execution(self):
        """Vérifie l'exécution d'un nœud d'action de type Webhook sortant (HTTP Request)."""
        from unittest.mock import patch, AsyncMock

        webhook_workflow = WorkflowModel(
            name="Outbound Webhook Workflow",
            active=True,
            version=1,
            trigger_module="commerce",
            trigger_event="order.created",
            nodes=[
                {"id": "t1", "type": "core.trigger_event", "name": "Trigger", "configuration": {}},
                {
                    "id": "w1",
                    "type": "core.http_request",
                    "name": "Send To External API",
                    "configuration": {
                        "url": "https://api.external.com/orders/{order.id}",
                        "method": "POST",
                        "body_type": "json",
                        "headers": {"X-Custom": "MELODI-Outbound"},
                        "body": {"order_ref": "{payload.order.id}", "total": "{payload.order.total}"},
                    },
                },
            ],
            connections=[{"source_node": "t1", "source_output": "main", "target_node": "w1"}],
        )
        webhook_workflow.id = 5

        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_resp.headers = {"content-type": "application/json"}
        mock_resp.json = MagicMock(return_value={"result": "received", "external_id": 9999})
        mock_resp.text = '{"result": "received", "external_id": 9999}'

        mock_client = AsyncMock()
        mock_client.request = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        context = {
            "payload": {"order": {"id": 105, "total": 250000}},
            "steps": {},
            "variables": {},
        }

        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await ExecutionEngine.execute(webhook_workflow, context, self.app)

        self.assertEqual(result["status"], "success")
        self.assertIn("w1", result["steps"])
        step_result = result["steps"]["w1"]
        self.assertEqual(step_result["status_code"], 201)
        self.assertEqual(step_result["body"]["external_id"], 9999)

        # Vérification des arguments d'appel
        mock_client.request.assert_called_once()
        call_kwargs = mock_client.request.call_args.kwargs
        self.assertEqual(call_kwargs["url"], "https://api.external.com/orders/105")
        self.assertEqual(call_kwargs["method"], "POST")
        self.assertEqual(call_kwargs["json"]["order_ref"], 105)
        self.assertEqual(call_kwargs["json"]["total"], 250000)

    async def test_multi_block_condition_workflow_execution(self):
        """Vérifie l'exécution d'un workflow complet avec blocs de conditions multiples (OR interne, AND global)."""
        multi_block_wf = WorkflowModel(
            name="Multi Block WF",
            active=True,
            version=1,
            trigger_module="commerce",
            trigger_event="order.created",
            nodes=[
                {"id": "t1", "type": "core.trigger_event", "name": "Trigger", "configuration": {}},
                {
                    "id": "c1",
                    "type": "core.if_else",
                    "name": "Multi Block Conditions",
                    "configuration": {
                        "logic": "AND",
                        "rules": [
                            {
                                "logic": "OR",
                                "rules": [
                                    {"field": "payload.order.total", "operator": ">=", "value": 500000},
                                    {"field": "payload.order.customer.tags", "operator": "contains", "value": "vip"},
                                ],
                            },
                            {
                                "logic": "OR",
                                "rules": [
                                    {"field": "payload.order.currency", "operator": "==", "value": "XAF"},
                                    {"field": "payload.order.currency", "operator": "==", "value": "EUR"},
                                ],
                            },
                        ],
                    },
                },
                {
                    "id": "a1",
                    "type": "core.module_action",
                    "name": "Action",
                    "configuration": {
                        "module": "notification",
                        "action": "create",
                        "parameters": {"title": "Succès multi-blocs"},
                    },
                },
            ],
            connections=[
                {"source_node": "t1", "source_output": "main", "target_node": "c1"},
                {"source_node": "c1", "source_output": "true", "target_node": "a1"},
            ],
        )
        multi_block_wf.id = 99

        # Cas 1: Total bas (<500000) mais tag 'vip' (Bloc 1 validé via 2e règle OR) ET Devise 'XAF' (Bloc 2 validé)
        ctx_pass = {
            "payload": {
                "order": {"total": 10000, "customer": {"tags": ["vip"]}, "currency": "XAF"}
            },
            "steps": {},
            "variables": {},
        }
        res_pass = await ExecutionEngine.execute(multi_block_wf, ctx_pass, self.app)
        self.assertEqual(res_pass["status"], "success")
        self.assertTrue(self.notification_created)
        self.assertIn("a1", res_pass["steps"])

        # Reset flag
        self.notification_created = False

        # Cas 2: Bloc 1 valide (tag 'vip'), mais Devise 'USD' (Bloc 2 échoue) -> Action non exécutée
        ctx_fail = {
            "payload": {
                "order": {"total": 10000, "customer": {"tags": ["vip"]}, "currency": "USD"}
            },
            "steps": {},
            "variables": {},
        }
        res_fail = await ExecutionEngine.execute(multi_block_wf, ctx_fail, self.app)
        self.assertEqual(res_fail["status"], "success")
        self.assertFalse(self.notification_created)
        self.assertNotIn("a1", res_fail["steps"])



class TestAutomationServiceAndDynamicTriggers(unittest.IsolatedAsyncioTestCase):
    """4. Tests de l'AutomationService : écoute dynamique des hooks et gestion des workflows."""

    async def test_event_listener_dispatch(self):
        app = MockApp()
        executed_workflows = []

        class MockExecutor:
            async def run(self, engine, workflow, context, current_app):
                executed_workflows.append(workflow.id)

        service = AutomationService(app, executor=MockExecutor())

        # Création de deux workflows : un actif et un inactif
        wf_active = WorkflowModel(
            name="Active WF",
            active=True,
            version=1,
            trigger_module="commerce",
            trigger_event="order.paid",
            nodes=[],
            connections=[],
        )
        wf_active.id = 10

        wf_inactive = WorkflowModel(
            name="Inactive WF",
            active=False,
            version=1,
            trigger_module="commerce",
            trigger_event="order.paid",
            nodes=[],
            connections=[],
        )
        wf_inactive.id = 11

        app.db_store["tables"][WorkflowModel][10] = wf_active
        app.db_store["tables"][WorkflowModel][11] = wf_inactive

        # Souscription aux événements
        service._subscribe_event("commerce", "order.paid")

        # Patch simple de WorkflowRepository pour le test en mémoire
        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository
        orig_get = WorkflowRepository.get_active_workflows_for_event
        WorkflowRepository.get_active_workflows_for_event = AsyncMock(return_value=[wf_active])

        try:
            # Émission de l'événement sur le système de hooks de MELODI
            await app.hook_manager.event_listener.notify("commerce", "order.paid", {"order_id": 999})
            await asyncio.sleep(0.01)

            # Vérifie que seul le workflow actif a été exécuté
            self.assertIn(10, executed_workflows)
            self.assertNotIn(11, executed_workflows)
        finally:
            WorkflowRepository.get_active_workflows_for_event = orig_get

    async def test_event_and_webhook_triggers_share_payload_contract(self):
        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository
        from modules.melodi_automation.nodes.builtin.trigger_nodes import EventTriggerNode, WebhookTriggerNode

        app = MockApp()
        captured_contexts = []

        class MockExecutor:
            async def run(self, engine, workflow, context, current_app):
                captured_contexts.append(context)

        service = AutomationService(app, executor=MockExecutor())
        payload = {"order": {"id": "order-123"}}
        event_workflow = WorkflowModel(
            name="Event payload contract",
            active=True,
            version=1,
            trigger_module="commerce",
            trigger_event="order.created",
            nodes=[],
            connections=[],
        )
        webhook_workflow = WorkflowModel(
            name="Webhook payload contract",
            active=True,
            version=1,
            trigger_type="webhook",
            webhook_token="payload-contract-token",
            trigger_module="webhook",
            trigger_event="inbound",
            nodes=[],
            connections=[],
        )
        original_get_events = WorkflowRepository.get_active_workflows_for_event
        original_get_webhook = WorkflowRepository.get_active_workflow_by_webhook_token

        try:
            WorkflowRepository.get_active_workflows_for_event = AsyncMock(return_value=[event_workflow])
            await service.handle_event_notification("commerce", "order.created", payload)

            WorkflowRepository.get_active_workflow_by_webhook_token = AsyncMock(return_value=webhook_workflow)
            request_data = {
                "body": {"payload": payload},
                "headers": {"content-type": "application/json"},
                "query": {},
                "method": "POST",
            }
            await service.handle_webhook_trigger("payload-contract-token", request_data)

            with self.assertRaisesRegex(ValueError, "objet JSON 'payload'"):
                await service.handle_webhook_trigger(
                    "payload-contract-token",
                    {"body": payload, "headers": {}, "query": {}, "method": "POST"},
                )

            event_context, webhook_context = captured_contexts
            self.assertEqual(event_context["payload"], payload)
            self.assertEqual(webhook_context["payload"], payload)
            self.assertEqual(event_context["event"]["payload"], webhook_context["event"]["payload"])

            event_node_result = await EventTriggerNode().execute({}, {}, event_context, app)
            webhook_node_result = await WebhookTriggerNode().execute({}, {}, webhook_context, app)
            self.assertEqual(event_node_result.output_data, payload)
            self.assertEqual(webhook_node_result.output_data, payload)
            self.assertEqual(webhook_context["webhook"], request_data)
        finally:
            WorkflowRepository.get_active_workflows_for_event = original_get_events
            WorkflowRepository.get_active_workflow_by_webhook_token = original_get_webhook

    async def test_webhook_simulation_uses_canonical_payload_context(self):
        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository

        app = MockApp()
        workflow = WorkflowModel(
            name="Webhook simulation",
            trigger_type="webhook",
            trigger_module="webhook",
            trigger_event="inbound",
            nodes=[],
            connections=[],
        )
        payload = {"amount": 550000, "customer": "Client Externe", "status": "paid"}
        captured = {}

        async def capture_execution(wf, context, current_app):
            captured.update(context)
            return {"status": "success"}

        original_get = WorkflowRepository.get_workflow_by_id
        original_execute = ExecutionEngine.execute
        try:
            WorkflowRepository.get_workflow_by_id = AsyncMock(return_value=workflow)
            ExecutionEngine.execute = AsyncMock(side_effect=capture_execution)
            await AutomationService(app).test_workflow("workflow-id", payload)
        finally:
            WorkflowRepository.get_workflow_by_id = original_get
            ExecutionEngine.execute = original_execute

        self.assertEqual(captured["payload"], payload)
        self.assertEqual(captured["webhook"]["body"], {"payload": payload})
        self.assertEqual(captured["webhook"]["method"], "POST")

    async def test_multiple_workflows_same_event(self):
        """Vérifie que plusieurs workflows actifs sur le même événement s'exécutent indépendamment."""
        app = MockApp()
        executed_workflows = []

        class MockExecutor:
            async def run(self, engine, workflow, context, current_app):
                executed_workflows.append(workflow.id)

        service = AutomationService(app, executor=MockExecutor())

        wf1 = WorkflowModel(name="WF 1", active=True, version=1, trigger_module="commerce", trigger_event="order.created", nodes=[], connections=[])
        wf1.id = 21
        wf2 = WorkflowModel(name="WF 2", active=True, version=1, trigger_module="commerce", trigger_event="order.created", nodes=[], connections=[])
        wf2.id = 22

        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository
        orig_get = WorkflowRepository.get_active_workflows_for_event
        WorkflowRepository.get_active_workflows_for_event = AsyncMock(return_value=[wf1, wf2])

        try:
            service._subscribe_event("commerce", "order.created")
            await app.hook_manager.event_listener.notify("commerce", "order.created", {"order": {"id": 1}})
            await asyncio.sleep(0.01)

            self.assertIn(21, executed_workflows)
            self.assertIn(22, executed_workflows)
        finally:
            WorkflowRepository.get_active_workflows_for_event = orig_get

    async def test_only_internal_event_workflows_are_subscribed(self):
        app = MockApp()
        event_workflow = WorkflowModel(
            name="Internal event",
            active=True,
            trigger_type="event",
            trigger_module="commerce",
            trigger_event="order.created",
            nodes=[],
            connections=[],
        )
        webhook_workflow = WorkflowModel(
            name="Webhook",
            active=True,
            trigger_type="webhook",
            trigger_module="webhook",
            trigger_event="inbound",
            nodes=[],
            connections=[],
        )
        app.db_store["tables"][WorkflowModel].update({event_workflow.id: event_workflow, webhook_workflow.id: webhook_workflow})

        service = AutomationService(app)
        await service.register_all_active_triggers()

        self.assertEqual(
            set(app.hook_manager.event_listener._events["commerce"]),
            {"order.created"},
        )
        self.assertNotIn("webhook", app.hook_manager.event_listener._events)

    async def test_inbound_webhook_trigger_execution(self):
        """Vérifie le déclenchement d'un workflow via Webhook HTTP entrant avec multi-conditions."""
        app = MockApp()
        notification_called = []

        async def mock_notif(payload: dict) -> dict:
            notification_called.append(payload)
            return {"status": "ok"}

        app.hook_manager.action.register("notification", "notify", mock_notif)

        wf_webhook = WorkflowModel(
            name="Inbound Webhook WF",
            active=True,
            version=1,
            trigger_type="webhook",
            webhook_token="tok_test_webhook_123",
            trigger_module="webhook",
            trigger_event="inbound",
            nodes=[
                {"id": "t1", "type": "core.trigger_webhook", "name": "Webhook Trigger", "configuration": {}},
                {
                    "id": "c1",
                    "type": "core.if_else",
                    "name": "Multi-Conditions",
                    "configuration": {
                        "logic": "AND",
                        "rules": [
                            {"field": "payload.amount", "operator": ">=", "value": 1000},
                            {"field": "payload.status", "operator": "==", "value": "paid"},
                        ],
                    },
                },
                {
                    "id": "a1",
                    "type": "core.module_action",
                    "name": "Notify Action",
                    "configuration": {
                        "module": "notification",
                        "action": "notify",
                        "parameters": {
                            "amount": "{payload.amount}",
                            "customer": "{payload.customer}",
                        },
                    },
                },
            ],
            connections=[
                {"source_node": "t1", "source_output": "main", "target_node": "c1"},
                {"source_node": "c1", "source_output": "true", "target_node": "a1"},
            ],
        )
        wf_webhook.id = 30
        app.db_store["tables"][WorkflowModel][30] = wf_webhook

        service = AutomationService(app)

        # Patch get_active_workflow_by_webhook_token sur le repository
        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository
        orig_get_wh = WorkflowRepository.get_active_workflow_by_webhook_token
        WorkflowRepository.get_active_workflow_by_webhook_token = AsyncMock(return_value=wf_webhook)

        try:
            # 1. Payload qui remplit les 2 conditions (amount >= 1000 et status == 'paid')
            req_data = {
                "body": {"payload": {"amount": 2500, "status": "paid", "customer": "Acme Corp"}},
                "headers": {"content-type": "application/json"},
                "query": {},
                "method": "POST",
            }
            res = await service.handle_webhook_trigger("tok_test_webhook_123", req_data, sync_wait=True)

            self.assertEqual(res["status"], "success")
            self.assertIn("execution_id", res)
            self.assertEqual(len(notification_called), 1)
            self.assertEqual(notification_called[0]["customer"], "Acme Corp")
            self.assertEqual(notification_called[0]["amount"], 2500)

            # 2. Payload qui ne remplit PAS les conditions (status != 'paid')
            req_data_fail = {
                "body": {"payload": {"amount": 2500, "status": "pending", "customer": "Acme Corp"}},
                "headers": {"content-type": "application/json"},
                "query": {},
                "method": "POST",
            }
            res_fail = await service.handle_webhook_trigger("tok_test_webhook_123", req_data_fail, sync_wait=True)
            self.assertEqual(res_fail["status"], "success")
            self.assertIn("execution_id", res_fail)
            # L'action n'a pas été appelée une seconde fois car condition était fausse
            self.assertEqual(len(notification_called), 1)

        finally:
            WorkflowRepository.get_active_workflow_by_webhook_token = orig_get_wh

    async def test_inbound_webhook_invalid_token(self):
        """Vérifie le rejet d'un webhook avec un token inexistant ou invalide."""
        app = MockApp()
        service = AutomationService(app)

        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository
        orig_get_wh = WorkflowRepository.get_active_workflow_by_webhook_token
        WorkflowRepository.get_active_workflow_by_webhook_token = AsyncMock(return_value=None)

        try:
            with self.assertRaises(ValueError) as ctx:
                await service.handle_webhook_trigger("unknown_token", {"body": {}}, sync_wait=True)
            self.assertIn("unknown_token", str(ctx.exception))
        finally:
            WorkflowRepository.get_active_workflow_by_webhook_token = orig_get_wh

    async def test_regenerate_webhook_token(self):
        """Vérifie la régénération sécurisée du token webhook."""
        app = MockApp()
        wf = WorkflowModel(name="WF Token", active=True, version=1, trigger_type="webhook", webhook_token="old_token_123", trigger_module="webhook", trigger_event="inbound", nodes=[], connections=[])
        wf.id = 55
        app.db_store["tables"][WorkflowModel][55] = wf

        service = AutomationService(app)
        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository
        orig_get_wf = WorkflowRepository.get_workflow_by_id
        WorkflowRepository.get_workflow_by_id = AsyncMock(return_value=wf)
        orig_upd_wf = WorkflowRepository.update_workflow
        WorkflowRepository.update_workflow = AsyncMock(return_value=wf)

        try:
            new_token = await service.regenerate_webhook_token(55)
            self.assertNotEqual(new_token, "old_token_123")
            self.assertTrue(len(new_token) >= 16)
        finally:
            WorkflowRepository.get_workflow_by_id = orig_get_wf
            WorkflowRepository.update_workflow = orig_upd_wf


class TestWorkflowRepositoryAndVersioning(unittest.IsolatedAsyncioTestCase):
    """5. Tests du repository et de l'incrémentation de version automatique."""

    async def test_version_increment_on_definition_change(self):
        from modules.melodi_automation.models.automation_models import WorkflowVersionModel
        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository
        store = {"_sequences": {}, "tables": {WorkflowModel: {}}}
        session = InMemoryAsyncSession(store)

        wf = await WorkflowRepository.create_workflow(
            session=session,
            name="Version Test WF",
            trigger_module="test",
            trigger_event="event",
            nodes=[{"id": "n1"}],
            connections=[],
        )
        self.assertEqual(wf.version, 1)

        # Les métadonnées et la structure font partie de la définition versionnée.
        await WorkflowRepository.update_workflow(session, wf.id, name="Renamed WF")
        self.assertEqual(wf.version, 2)

        # Une modification des nœuds crée une nouvelle révision.
        await WorkflowRepository.update_workflow(session, wf.id, nodes=[{"id": "n1"}, {"id": "n2"}])
        self.assertEqual(wf.version, 3)

        versions = await WorkflowRepository.list_workflow_versions(session, wf.id)
        self.assertEqual([item.version for item in versions], [3, 2, 1])
        self.assertEqual(versions[-1].snapshot["nodes"], [{"id": "n1"}])

        restored = await WorkflowRepository.restore_workflow_version(session, wf.id, 1)
        self.assertEqual(restored.version, 4)
        self.assertEqual(restored.name, "Version Test WF")
        self.assertEqual(restored.nodes, [{"id": "n1"}])
        self.assertEqual(
            [item.version for item in await WorkflowRepository.list_workflow_versions(session, wf.id)],
            [4, 3, 2, 1],
        )

    async def test_trigger_type_switch_manages_webhook_token(self):
        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository

        store = {"_sequences": {}, "tables": {WorkflowModel: {}}}
        session = InMemoryAsyncSession(store)
        workflow = await WorkflowRepository.create_workflow(
            session=session,
            name="Trigger switch",
            trigger_module="commerce",
            trigger_event="order.created",
        )

        await WorkflowRepository.update_workflow(session, workflow.id, trigger_type="webhook")
        self.assertTrue(workflow.webhook_token)
        webhook_node = {
            "id": "trigger",
            "type": "core.trigger_webhook",
            "configuration": {"webhook_token": workflow.webhook_token},
        }
        await WorkflowRepository.update_workflow(session, workflow.id, nodes=[webhook_node])
        latest = await WorkflowRepository.get_workflow_version(session, workflow.id, workflow.version)
        self.assertNotIn("webhook_token", latest.snapshot["nodes"][0]["configuration"])
        await WorkflowRepository.update_workflow(
            session,
            workflow.id,
            trigger_type="event",
            trigger_module="commerce",
            trigger_event="order.paid",
        )
        self.assertIsNone(workflow.webhook_token)
        self.assertEqual(workflow.version, 4)


class TestAdvancedNodesAndDAGExecution(unittest.IsolatedAsyncioTestCase):
    """6. Tests du système de nœuds avancé (n8n-style), multi-ports et découverte de nœuds tiers."""

    def setUp(self):
        from modules.melodi_automation.nodes.registry import NodeRegistry
        NodeRegistry.clear()
        NodeRegistry.register_default_nodes()

    async def test_node_registry_and_third_party_discovery(self):
        from modules.melodi_automation.nodes.registry import NodeRegistry
        from modules.melodi_automation.services.action_registry_service import ActionRegistryService

        # 1. Vérification des nœuds natifs
        nodes = NodeRegistry.list_nodes()
        node_ids = {n["id"] for n in nodes}
        self.assertIn("core.trigger_event", node_ids)
        self.assertIn("core.trigger_webhook", node_ids)
        self.assertIn("core.if_else", node_ids)
        self.assertIn("core.switch", node_ids)
        self.assertIn("core.set_fields", node_ids)
        self.assertIn("core.code_transform", node_ids)
        self.assertIn("core.http_request", node_ids)

        # 2. Simulation d'un module tiers 'commerce' qui expose un nœud personnalisé via l'action automation.register_nodes
        app = MockApp()
        async def mock_commerce_nodes(payload):
            return [
                {
                    "id": "commerce.create_invoice",
                    "name": "Créer une Facture",
                    "action": "create_invoice",
                    "description": "Génère une facture pour un client",
                    "inputs": [{"id": "main", "label": "Entrée"}],
                    "outputs": [{"id": "main", "label": "Facture générée"}],
                    "schema": {"customer_id": {"type": "string", "required": True}},
                }
            ]

        app.hook_manager.action.register("commerce", "automation.register_nodes", mock_commerce_nodes)
        from modules.melodi_automation_demo.nodes.definitions import DEMO_NODE_DEFINITIONS
        app.hook_manager.action.register(
            "melodi_automation_demo",
            "automation.expose_nodes",
            AsyncMock(return_value=DEMO_NODE_DEFINITIONS),
        )

        # Découverte par le NodeRegistry
        await NodeRegistry.discover_module_nodes(app)
        updated_nodes = NodeRegistry.list_nodes()
        updated_ids = {n["id"] for n in updated_nodes}

        self.assertIn("commerce.create_invoice", updated_ids)
        comm_node = NodeRegistry.get("commerce.create_invoice")
        self.assertEqual(comm_node.name, "Créer une Facture")
        self.assertEqual(comm_node.module_name, "commerce")
        weather_node = NodeRegistry.get("demo.get_weather")
        self.assertIsNotNone(weather_node)
        self.assertEqual(weather_node.category.value, "integration")
        self.assertEqual(set(weather_node.get_schema()), {"city_name", "latitude", "longitude", "save_to_file"})

    async def test_demo_module_registers_nodes_through_automation_hook(self):
        from modules.melodi_automation.nodes.registry import NodeRegistry
        from modules.melodi_automation.module import MelodiAutomationModule
        from modules.melodi_automation_demo.module import MelodiAutomationDemoModule

        NodeRegistry.clear()
        app = MockApp()
        automation_module = MelodiAutomationModule()
        automation_module.app = app
        app.hook_manager.action.register("melodi_automation", "register_nodes", automation_module.action_register_nodes)

        demo_module = MelodiAutomationDemoModule()
        demo_module.app = app
        await demo_module._register_custom_nodes()

        weather_node = NodeRegistry.get("demo.get_weather")
        self.assertIsNotNone(weather_node)
        self.assertEqual(weather_node.category.value, "integration")

    async def test_module_dependency_metadata_formats(self):
        from core.module.module_manager import ModuleManager

        self.assertEqual(
            ModuleManager.get_module_dependencies({"depends": ["base", "melodi_automation"]}),
            ["base", "melodi_automation"],
        )
        self.assertEqual(
            ModuleManager.get_module_dependencies({"depends": {"modules": ["base"]}}),
            ["base"],
        )

    async def test_dag_branching_if_else_execution(self):
        """Vérifie le routage multi-sorties d'un nœud If/Else : branche Vrai vs Faux."""
        app = MockApp()

        vip_action_called = []
        std_action_called = []

        async def mock_vip(payload):
            vip_action_called.append(payload)
            return {"vip_discount": 20}

        async def mock_std(payload):
            std_action_called.append(payload)
            return {"vip_discount": 0}

        app.hook_manager.action.register("crm", "apply_vip", mock_vip)
        app.hook_manager.action.register("crm", "apply_std", mock_std)

        # Graphe DAG :
        # Trigger -> If/Else (amount >= 1000)
        #   [true]  -> Action VIP
        #   [false] -> Action Standard
        dag_wf = WorkflowModel(
            name="DAG If/Else Workflow",
            active=True,
            version=1,
            trigger_module="commerce",
            trigger_event="order.created",
            nodes=[
                {"id": "n_trig", "type": "core.trigger_event", "name": "Trigger", "configuration": {}},
                {
                    "id": "n_if",
                    "type": "core.if_else",
                    "name": "Check VIP Amount",
                    "configuration": {
                        "logic": "AND",
                        "rules": [{"field": "payload.amount", "operator": ">=", "value": 1000}],
                    },
                },
                {
                    "id": "n_vip",
                    "type": "core.module_action",
                    "name": "Action VIP",
                    "configuration": {"module": "crm", "action": "apply_vip", "parameters": {"order_id": "{payload.order_id}"}},
                },
                {
                    "id": "n_std",
                    "type": "core.module_action",
                    "name": "Action Standard",
                    "configuration": {"module": "crm", "action": "apply_std", "parameters": {"order_id": "{payload.order_id}"}},
                },
            ],
            connections=[
                {"source_node": "n_trig", "source_output": "main", "target_node": "n_if", "target_input": "main"},
                {"source_node": "n_if", "source_output": "true", "target_node": "n_vip", "target_input": "main"},
                {"source_node": "n_if", "source_output": "false", "target_node": "n_std", "target_input": "main"},
            ],
        )
        dag_wf.id = 88
        app.db_store["tables"][WorkflowModel][88] = dag_wf

        # Cas 1 : Montant 1500 >= 1000 -> Branche 'true' activée, 'false' ignorée
        vip_action_called.clear()
        std_action_called.clear()
        ctx_vip = {"payload": {"order_id": "CMD-001", "amount": 1500}, "steps": {}}
        res_vip = await ExecutionEngine.execute(dag_wf, ctx_vip, app)

        self.assertEqual(res_vip["status"], "success")
        self.assertEqual(len(vip_action_called), 1)
        self.assertEqual(len(std_action_called), 0)
        self.assertIn("n_vip", res_vip["steps"])
        self.assertNotIn("n_std", res_vip["steps"])

        # Cas 2 : Montant 400 < 1000 -> Branche 'false' activée, 'true' ignorée
        vip_action_called.clear()
        std_action_called.clear()
        ctx_std = {"payload": {"order_id": "CMD-002", "amount": 400}, "steps": {}}
        res_std = await ExecutionEngine.execute(dag_wf, ctx_std, app)

        self.assertEqual(res_std["status"], "success")
        self.assertEqual(len(vip_action_called), 0)
        self.assertEqual(len(std_action_called), 1)
        self.assertNotIn("n_vip", res_std["steps"])
        self.assertIn("n_std", res_std["steps"])

    async def test_legacy_node_type_is_rejected(self):
        app = MockApp()
        workflow = WorkflowModel(
            name="Legacy node type",
            active=True,
            version=1,
            trigger_module="test",
            trigger_event="legacy",
            nodes=[{"id": "legacy_trigger", "type": "trigger", "name": "Legacy Trigger"}],
            connections=[],
        )
        workflow.id = "legacy-workflow"

        result = await ExecutionEngine.execute(workflow, {"payload": {}, "steps": {}}, app)

        self.assertEqual(result["status"], "failed")
        self.assertIn("Type de nœud non enregistré", result["error"])

    async def test_switch_node_multi_branching_execution(self):
        """Vérifie le routage multi-branches du nœud Switch."""
        app = MockApp()

        handled_cases = []
        async def mock_handler(payload):
            handled_cases.append(payload.get("status"))
            return {"ok": True}

        app.hook_manager.action.register("order", "handle_status", mock_handler)

        switch_wf = WorkflowModel(
            name="Switch Workflow",
            active=True,
            version=1,
            trigger_module="order",
            trigger_event="status_changed",
            nodes=[
                {"id": "trig", "type": "core.trigger_event", "name": "Trigger"},
                {
                    "id": "switch_node",
                    "type": "core.switch",
                    "name": "Switch Status",
                    "configuration": {
                        "field": "payload.status",
                        "cases": [
                            {"id": "paid_branch", "operator": "==", "value": "paid"},
                            {"id": "cancelled_branch", "operator": "==", "value": "cancelled"},
                        ],
                    },
                },
                {
                    "id": "act_paid",
                    "type": "core.module_action",
                    "configuration": {"module": "order", "action": "handle_status", "parameters": {"status": "paid"}},
                },
                {
                    "id": "act_cancelled",
                    "type": "core.module_action",
                    "configuration": {"module": "order", "action": "handle_status", "parameters": {"status": "cancelled"}},
                },
            ],
            connections=[
                {"source_node": "trig", "source_output": "main", "target_node": "switch_node", "target_input": "main"},
                {"source_node": "switch_node", "source_output": "paid_branch", "target_node": "act_paid", "target_input": "main"},
                {"source_node": "switch_node", "source_output": "cancelled_branch", "target_node": "act_cancelled", "target_input": "main"},
            ],
        )
        switch_wf.id = 89
        app.db_store["tables"][WorkflowModel][89] = switch_wf

        # Test statut "paid"
        handled_cases.clear()
        res_paid = await ExecutionEngine.execute(switch_wf, {"payload": {"status": "paid"}}, app)
        self.assertEqual(res_paid["status"], "success")
        self.assertEqual(handled_cases, ["paid"])

        # Test statut "cancelled"
        handled_cases.clear()
        res_canc = await ExecutionEngine.execute(switch_wf, {"payload": {"status": "cancelled"}}, app)
        self.assertEqual(res_canc["status"], "success")
        self.assertEqual(handled_cases, ["cancelled"])

    async def test_set_fields_and_code_transform_execution(self):
        """Vérifie la création de variables (Set Fields) et le calcul sécurisé (Code Transform)."""
        app = MockApp()

        pipeline_wf = WorkflowModel(
            name="Data Pipeline WF",
            active=True,
            version=1,
            trigger_module="test",
            trigger_event="calc",
            nodes=[
                {"id": "t1", "type": "core.trigger_event", "name": "Trigger"},
                {
                    "id": "set1",
                    "type": "core.set_fields",
                    "name": "Set VAT and Tag",
                    "configuration": {
                        "mode": "merge",
                        "fields": [
                            {"key": "tag", "value": "PROMO2026", "type": "string"},
                            {"key": "tax_rate", "value": "0.1925", "type": "number"},
                        ],
                    },
                },
                {
                    "id": "calc1",
                    "type": "core.code_transform",
                    "name": "Calculate Total TTC",
                    "configuration": {
                        "expression": "{'ttc': round(payload.get('amount', 0) * (1 + input.get('tax_rate', 0)), 2), 'tag': input.get('tag')}",
                    },
                },
            ],
            connections=[
                {"source_node": "t1", "source_output": "main", "target_node": "set1", "target_input": "main"},
                {"source_node": "set1", "source_output": "main", "target_node": "calc1", "target_input": "main"},
            ],
        )
        pipeline_wf.id = 90
        app.db_store["tables"][WorkflowModel][90] = pipeline_wf

        ctx = {"payload": {"amount": 1000}, "steps": {}}
        res = await ExecutionEngine.execute(pipeline_wf, ctx, app)

        self.assertEqual(res["status"], "success")
        self.assertIn("calc1", res["steps"])
        calc_out = res["steps"]["calc1"]
        self.assertEqual(calc_out["ttc"], 1192.5)
        self.assertEqual(calc_out["tag"], "PROMO2026")

    async def test_set_fields_accepts_serialized_configuration(self):
        """Accepte les champs sérialisés sans traiter les chaînes comme des dictionnaires."""
        import json
        from modules.melodi_automation.nodes.builtin.data_nodes import SetFieldsNode

        app = MockApp()
        node = SetFieldsNode()
        field = {"key": "label", "value": "ready", "type": "string"}

        for fields in (json.dumps([field]), [json.dumps(field), "invalid"]):
            result = await node.execute({}, {"fields": fields}, {}, app)
            self.assertEqual(result.output_data, {"label": "ready"})


class TestV2ImprovementsAndExportImport(unittest.IsolatedAsyncioTestCase):
    """
    Tests unitaires des améliorations v2 :
    - Non-régression datetime naive (absence de tzinfo pour compatibilité PostgreSQL TIMESTAMP WITHOUT TIME ZONE)
    - Exportation et Importation de workflows
    - Exposition explicite des nœuds via le hook 'automation.expose_nodes' et propagation des résultats au contexte
    """

    async def asyncSetUp(self):
        import json
        from modules.melodi_automation.nodes.registry import NodeRegistry
        NodeRegistry.clear()
        NodeRegistry.ensure_initialized()

    async def test_workflow_naive_datetimes(self):
        """Vérifie que les dates créées sont bien tz-naive (sans tzinfo) pour éviter le crash PostgreSQL."""
        from modules.melodi_automation.repositories.workflow_repository import WorkflowRepository
        app = MockApp()
        async with app.db.get_session() as session:
            wf = await WorkflowRepository.create_workflow(
                session=session,
                name="Naive Date Test WF",
                trigger_module="commerce",
                trigger_event="order.created",
            )
            await session.commit()

            self.assertIsNone(wf.created_at.tzinfo, "created_at ne doit pas avoir de tzinfo pour PostgreSQL")
            self.assertIsNone(wf.updated_at.tzinfo, "updated_at ne doit pas avoir de tzinfo pour PostgreSQL")

    async def test_workflow_export_and_import(self):
        """Vérifie la sérialisation pour l'export et la réimportation correcte."""
        import json
        app = MockApp()
        service = AutomationService(app)

        # 1. Création d'un workflow source
        wf = await service.create_workflow(
            name="Workflow Original",
            description="Description test",
            trigger_type="event",
            trigger_module="commerce",
            trigger_event="order.paid",
            nodes=[
                {"id": "trig_1", "type": "core.trigger_event", "name": "Déclencheur"},
                {"id": "node_log", "type": "core.logger", "name": "Log 1", "configuration": {"message": "Test"}},
            ],
            connections=[
                {"source_node": "trig_1", "source_output": "main", "target_node": "node_log", "target_input": "main"}
            ],
        )

        # 2. Simulation de l'export JSON
        export_dict = {
            "melodi_automation_version": "1.0",
            "name": wf.name,
            "description": wf.description,
            "trigger_type": wf.trigger_type,
            "trigger_module": wf.trigger_module,
            "trigger_event": wf.trigger_event,
            "nodes": wf.nodes,
            "connections": wf.connections,
        }
        json_str = json.dumps(export_dict)
        imported_data = json.loads(json_str)

        # 3. Simulation de l'importation
        imported_wf = await service.create_workflow(
            name=(imported_data.get("name") or "") + " (Importé)",
            description=imported_data.get("description"),
            trigger_type=imported_data.get("trigger_type", "event"),
            trigger_module=imported_data.get("trigger_module", ""),
            trigger_event=imported_data.get("trigger_event", ""),
            nodes=imported_data.get("nodes", []),
            connections=imported_data.get("connections", []),
            active=False,
        )

        self.assertIn("Importé", imported_wf.name)
        self.assertFalse(imported_wf.active)
        self.assertEqual(len(imported_wf.nodes), 2)
        self.assertEqual(imported_wf.nodes[1]["id"], "node_log")
        self.assertEqual(len(imported_wf.connections), 1)

    async def test_expose_nodes_hook_and_result_propagation(self):
        """
        Vérifie qu'un module tiers déclarant 'automation.expose_nodes' :
        1. A ses nœuds automatiquement découverts dans NodeRegistry
        2. Renvoie un résultat qui est injecté dans le contexte d'exécution pour les étapes suivantes
        """
        from modules.melodi_automation.nodes.registry import NodeRegistry

        app = MockApp()

        # 1. Enregistrement du hook 'automation.expose_nodes' par le module tiers 'melodi_wallet'
        async def mock_wallet_expose_nodes(payload):
            return [
                {
                    "id": "melodi_wallet.pay_invoice",
                    "name": "Payer Facture",
                    "action": "pay_invoice",
                    "module": "melodi_wallet",
                    "schema": {
                        "wallet_id": {"type": "string", "required": True},
                        "amount": {"type": "number", "required": True},
                    },
                }
            ]

        # Simulation de l'action métier 'pay_invoice' retournant un résultat métier
        async def mock_pay_invoice_action(payload):
            return {
                "transaction_id": "tx_998877",
                "debited_amount": payload.get("amount"),
                "status": "completed",
            }

        app.hook_manager.action.register("melodi_wallet", "automation.expose_nodes", mock_wallet_expose_nodes)
        app.hook_manager.action.register("melodi_wallet", "pay_invoice", mock_pay_invoice_action)

        # Découverte par le NodeRegistry
        await NodeRegistry.discover_module_nodes(app)
        self.assertIsNotNone(NodeRegistry.get("melodi_wallet.pay_invoice"))

        # 2. Construction d'un workflow utilisant ce nœud personnalisé puis un nœud de calcul
        wf = WorkflowModel(
            name="Wallet Payment Workflow",
            trigger_module="commerce",
            trigger_event="order.created",
            trigger_type="event",
            active=True,
            nodes=[
                {"id": "t1", "type": "core.trigger_event", "name": "Trigger"},
                {
                    "id": "pay1",
                    "type": "melodi_wallet.pay_invoice",
                    "name": "Paiement Portefeuille",
                    "configuration": {"amount": 25000, "wallet_id": "w_123"},
                },
                {
                    "id": "transf1",
                    "type": "core.code_transform",
                    "name": "Vérifier statut paiement",
                    "configuration": {
                        "expression": "{'confirmed_tx': input.get('transaction_id'), 'is_done': input.get('status') == 'completed'}",
                    },
                },
            ],
            connections=[
                {"source_node": "t1", "source_output": "main", "target_node": "pay1", "target_input": "main"},
                {"source_node": "pay1", "source_output": "main", "target_node": "transf1", "target_input": "main"},
            ],
        )
        wf.id = 99
        app.db_store["tables"][WorkflowModel][99] = wf

        # 3. Exécution
        ctx = {"payload": {"order_id": "ord_55"}, "steps": {}}
        res = await ExecutionEngine.execute(wf, ctx, app)

        self.assertEqual(res["status"], "success")
        self.assertIn("pay1", res["steps"])
        self.assertEqual(res["steps"]["pay1"]["transaction_id"], "tx_998877")
        self.assertEqual(res["steps"]["pay1"]["status"], "completed")

        # Vérification que le nœud aval (transf1) a bien reçu les données du nœud tiers
        self.assertIn("transf1", res["steps"])
        self.assertEqual(res["steps"]["transf1"]["confirmed_tx"], "tx_998877")
class TestV3Features(unittest.IsolatedAsyncioTestCase):
    """Tests des fonctionnalités V3 : Inversion hook action, Export/Download avec Query Param, HttpRequestNode avancé."""

    async def test_action_hook_node_registration_inversion(self):
        """Vérifie qu'un module tiers expose son nœud en exécutant le hook action de melodi_automation."""
        from modules.melodi_automation.module import MelodiAutomationModule
        from modules.melodi_automation.nodes.registry import NodeRegistry

        app = MockApp()
        mod = MelodiAutomationModule()
        mod.app = app
        mod.dirname = "melodi_automation"
        mod._register_actions()

        # Un module tiers (ex: 'shipping_pro') exécute l'action 'register_node'
        custom_node_def = {
            "id": "shipping_pro.create_label",
            "name": "Créer bordereau d'envoi",
            "description": "Génère une étiquette de transporteur",
            "module": "shipping_pro",
            "action": "generate_label",
            "category": "business",
            "schema": {
                "weight_kg": {"type": "number", "required": True},
                "destination": {"type": "string", "required": True},
            },
            "outputs": [{"id": "main", "label": "Bordereau créé"}],
        }

        # Exécution du hook action
        result = await app.hook_manager.action.execute(
            "melodi_automation",
            "register_node",
            custom_node_def,
        )
        self.assertEqual(result.get("status"), "success")
        self.assertEqual(result.get("node_id"), "shipping_pro.create_label")

        # Le nœud doit être présent dans le registre
        node_instance = NodeRegistry.get("shipping_pro.create_label")
        self.assertIsNotNone(node_instance)
        self.assertEqual(node_instance.name, "Créer bordereau d'envoi")
        self.assertEqual(node_instance.category.value, "module")

        # Test batch avec register_nodes
        batch_result = await app.hook_manager.action.execute(
            "melodi_automation",
            "register_nodes",
            [
                {"id": "batch.node1", "name": "Node 1", "module": "batch"},
                {"id": "batch.node2", "name": "Node 2", "module": "batch"},
            ],
        )
        self.assertEqual(batch_result.get("status"), "success")
        self.assertEqual(batch_result.get("count"), 2)
        self.assertIsNotNone(NodeRegistry.get("batch.node1"))
        self.assertIsNotNone(NodeRegistry.get("batch.node2"))

    async def test_api_export_and_download_with_query_params(self):
        """Vérifie l'export et le téléchargement de workflow avec les paramètres query (?id=...)."""
        from modules.melodi_automation.controllers.api import AutomationAPIController

        app = MockApp()
        # Création d'un workflow en base
        wf = WorkflowModel(
            name="Workflow Test Export",
            description="Workflow export test",
            trigger_module="commerce",
            trigger_event="order.created",
            trigger_type="event",
            active=True,
            nodes=[{"id": "n1", "type": "core.trigger_event", "name": "Trigger"}],
            connections=[],
        )
        wf.id = "550e8400-e29b-41d4-a716-446655440000"
        app.db_store["tables"][WorkflowModel][wf.id] = wf

        # Mock Request & Response pour export_workflow
        class MockRequest:
            def __init__(self, query_params):
                self.query = query_params
                self.params = {}
                self.module = MagicMock(app=app)

        class MockResponse:
            def render_json(self, data, status_code=200):
                return {"json": data, "status_code": status_code}

        # 1. Test export avec ?id=42
        req_export = MockRequest({"id": wf.id})
        resp_export = await AutomationAPIController.export_workflow(req_export, MockResponse())
        self.assertEqual(resp_export["status_code"], 200)
        json_data = resp_export["json"]
        self.assertEqual(json_data["status"], "success")
        self.assertEqual(json_data["workflow_id"], wf.id)
        self.assertEqual(json_data["download_url"], f"/api/melodi_automation/workflows/download?id={wf.id}")
        self.assertIn("data", json_data)
        self.assertEqual(json_data["data"]["name"], "Workflow Test Export")

        # 2. Test download avec ?id=42
        req_dl = MockRequest({"id": wf.id})
        resp_dl = await AutomationAPIController.download_workflow_file(req_dl, MockResponse())
        # QuartResponse
        self.assertEqual(resp_dl.status_code, 200)
        self.assertIn("attachment; filename=", resp_dl.headers.get("Content-Disposition", ""))
        self.assertIn("workflow_Workflow_Test_Export.json", resp_dl.headers.get("Content-Disposition", ""))

    async def test_admin_builder_saves_event_trigger_from_trigger_node(self):
        import json
        from types import SimpleNamespace
        from modules.melodi_automation.controllers.web import AutomationWebController

        workflow_service = MagicMock()
        workflow_service.create_workflow = AsyncMock(return_value=SimpleNamespace(id="workflow-id"))
        app = SimpleNamespace(automation_service=workflow_service)
        request = SimpleNamespace(
            method="POST",
            query={},
            form={
                "name": "Event trigger test",
                "trigger_type": "event",
                "trigger": "commerce.order.created",
                "nodes_json": json.dumps([
                    {
                        "id": "node_trigger_1",
                        "type": "core.trigger_event",
                        "configuration": {
                            "trigger_module": "sales",
                            "trigger_event": "order.confirmed",
                        },
                    }
                ]),
                "connections_json": "[]",
            },
            module=SimpleNamespace(app=app, automation_service=workflow_service),
        )
        response = SimpleNamespace(redirect=MagicMock(return_value="redirected"))

        result = await AutomationWebController.admin_workflow_builder(request, response)

        self.assertEqual(result, "redirected")
        workflow_service.create_workflow.assert_awaited_once()
        saved_values = workflow_service.create_workflow.await_args.kwargs
        self.assertEqual(saved_values["trigger_module"], "sales")
        self.assertEqual(saved_values["trigger_event"], "order.confirmed")

    async def test_http_request_node_advanced_multipart_and_auth(self):
        """Vérifie le nœud HttpRequestNode avec authentification et pièces jointes multipart."""
        import tempfile
        import base64
        from pathlib import Path
        from modules.melodi_automation.nodes.builtin.integration_nodes import HttpRequestNode

        app = MockApp()
        node = HttpRequestNode()

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tf:
            tf.write(b"Contenu du fichier test disque")
            temp_path = tf.name

        try:
            # 1. Test Multipart avec fichier disque, base64 et contenu brut
            b64_content = base64.b64encode(b"Binaire base64").decode("utf-8")
            config = {
                "method": "POST",
                "url": "https://api.example.com/upload",
                "auth_type": "bearer",
                "auth_token": "my_secret_token_123",
                "body_type": "form_data",
                "form_fields": {
                    "client_name": "ACME Corp",
                    "ref": "{payload.order_id}",
                },
                "files": [
                    {
                        "field_name": "file_disk",
                        "file_source": "path",
                        "file_path": temp_path,
                        "filename": "custom_name.txt",
                    },
                    {
                        "field_name": "file_b64",
                        "file_source": "base64",
                        "base64_data": b64_content,
                        "filename": "image.png",
                        "content_type": "image/png",
                    },
                    {
                        "field_name": "file_raw",
                        "file_source": "content",
                        "content": "Texte généré dynamiquement",
                        "filename": "notes.txt",
                    },
                ],
            }

            captured_calls = []

            async def mock_request(self_client, method, url, **kwargs):
                captured_calls.append({"method": method, "url": url, "kwargs": kwargs})
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                mock_resp.json = MagicMock(return_value={"uploaded": True, "files_count": 3})
                mock_resp.headers = {"Content-Type": "application/json"}
                return mock_resp

            with unittest.mock.patch("httpx.AsyncClient.request", new=mock_request):
                context = {"payload": {"order_id": "ORD-7788"}}
                result = await node.execute({}, config, context, app)

            self.assertEqual(result.output_data["status_code"], 200)
            self.assertTrue(result.output_data["body"]["uploaded"])

            # Vérification des paramètres envoyés à httpx
            self.assertEqual(len(captured_calls), 1)
            call = captured_calls[0]
            self.assertEqual(call["method"], "POST")
            self.assertEqual(call["url"], "https://api.example.com/upload")
            self.assertEqual(call["kwargs"]["headers"]["Authorization"], "Bearer my_secret_token_123")
            self.assertEqual(call["kwargs"]["data"]["client_name"], "ACME Corp")
            self.assertEqual(call["kwargs"]["data"]["ref"], "ORD-7788")

            # Vérifier les 3 fichiers
            files = call["kwargs"]["files"]
            self.assertEqual(len(files), 3)

            # file_disk
            f0_field, (f0_name, f0_bytes, f0_ctype) = files[0]
            self.assertEqual(f0_field, "file_disk")
            self.assertEqual(f0_name, "custom_name.txt")
            self.assertEqual(f0_bytes, b"Contenu du fichier test disque")

            # file_b64
            f1_field, (f1_name, f1_bytes, f1_ctype) = files[1]
            self.assertEqual(f1_field, "file_b64")
            self.assertEqual(f1_name, "image.png")
            self.assertEqual(f1_bytes, b"Binaire base64")
            self.assertEqual(f1_ctype, "image/png")

            # file_raw
            f2_field, (f2_name, f2_bytes, f2_ctype) = files[2]
            self.assertEqual(f2_field, "file_raw")
            self.assertEqual(f2_name, "notes.txt")
            self.assertEqual(f2_bytes, b"Texte g\xc3\xa9n\xc3\xa9r\xc3\xa9 dynamiquement")

        finally:
            Path(temp_path).unlink(missing_ok=True)

    async def test_http_request_node_basic_auth_and_header_auth(self):
        """Vérifie HttpRequestNode avec Basic Auth et API Key header."""
        from modules.melodi_automation.nodes.builtin.integration_nodes import HttpRequestNode

        app = MockApp()
        node = HttpRequestNode()

        captured_calls = []

        async def mock_request(self_client, method, url, **kwargs):
            captured_calls.append({"method": method, "url": url, "kwargs": kwargs})
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json = MagicMock(return_value={"ok": True})
            mock_resp.headers = {}
            return mock_resp

        with unittest.mock.patch("httpx.AsyncClient.request", new=mock_request):
            # Test Basic Auth
            await node.execute(
                {},
                {
                    "method": "GET",
                    "url": "https://api.example.com/protected",
                    "auth_type": "basic",
                    "auth_username": "admin",
                    "auth_password": "secret_pwd",
                },
                {},
                app,
            )
            self.assertEqual(captured_calls[-1]["kwargs"]["auth"], ("admin", "secret_pwd"))

            # Test Header Auth (API Key)
            await node.execute(
                {},
                {
                    "method": "GET",
                    "url": "https://api.example.com/data",
                    "auth_type": "header",
                    "auth_header_name": "X-API-KEY",
                    "auth_header_value": "custom_key_999",
                },
                {},
                app,
            )
            self.assertEqual(captured_calls[-1]["kwargs"]["headers"]["X-API-KEY"], "custom_key_999")


class TestV4Features(unittest.IsolatedAsyncioTestCase):
    """Tests unitaires pour les fonctionnalités V4 (UUID, demo nodes context_dump et sum)."""

    async def test_uuid_workflow_id_generation(self):
        """Vérifie que les workflows reçoivent un ID au format UUID string par défaut."""
        import uuid
        wf = WorkflowModel(
            name="Workflow UUID",
            trigger_module="commerce",
            trigger_event="order.created",
        )
        self.assertIsInstance(wf.id, str)
        # Validation du format UUID (doit pouvoir être parsé sans erreur)
        parsed = uuid.UUID(wf.id)
        self.assertEqual(str(parsed), wf.id)

    async def test_demo_sum_node_execution(self):
        """Vérifie le nœud démo via son action de module et le hook générique."""
        from modules.melodi_automation.nodes.registry import NodeRegistry
        from modules.melodi_automation_demo.nodes.definitions import DEMO_NODE_DEFINITIONS
        from modules.melodi_automation_demo.services.node_actions import DemoNodeActions

        app = MockApp()
        actions = DemoNodeActions(app)
        app.hook_manager.action.register("melodi_automation_demo", "node_sum", actions.sum)
        node = NodeRegistry.register_custom_node(DEMO_NODE_DEFINITIONS[1], "melodi_automation_demo")

        config = {"a": "{payload.amount}", "b": 15.5}
        context = {
            "payload": {
                "amount": "24.5",
            }
        }

        res = await node.execute({}, config, context, app)
        self.assertEqual(res.output_data["a"], 24.5)
        self.assertEqual(res.output_data["b"], 15.5)
        self.assertEqual(res.output_data["r"], 40.0)

    async def test_demo_context_dump_node_execution(self):
        """Vérifie le nœud demo.context_dump qui génère un fichier JSON sur le disque."""
        import os
        import json
        from tempfile import TemporaryDirectory
        from modules.melodi_automation.nodes.registry import NodeRegistry
        from modules.melodi_automation_demo.nodes.definitions import DEMO_NODE_DEFINITIONS
        from modules.melodi_automation_demo.services.node_actions import DemoNodeActions

        app = MockApp()
        with TemporaryDirectory() as storage_dir:
            app.config = {"PATH_DIR_STORAGE": storage_dir}
            actions = DemoNodeActions(app)
            app.hook_manager.action.register("melodi_automation_demo", "node_context_dump", actions.context_dump)
            node = NodeRegistry.register_custom_node(DEMO_NODE_DEFINITIONS[0], "melodi_automation_demo")
            context = {
                "steps": {"n1": {"total": 500}},
                "payload": {"customer": "Demo Corp"},
            }
            input_data = {"item_id": 101}
            config = {
                "label": "Test Dump Direct",
                "input_data": "{input}",
                "context": "{context}",
            }

            res = await node.execute(input_data, config, context, app)
            out = res.output_data
            self.assertIn("dump_id", out)
            self.assertIn("file_path", out)
            self.assertTrue(os.path.exists(out["file_path"]))
            with open(out["file_path"], "r", encoding="utf-8") as f:
                dump_json = json.load(f)

            self.assertEqual(dump_json["label"], "Test Dump Direct")
            self.assertEqual(dump_json["input_data"]["item_id"], 101)
            self.assertEqual(dump_json["context"]["payload"]["customer"], "Demo Corp")


class TestSubWorkflowAndLoopPrevention(unittest.IsolatedAsyncioTestCase):
    """Tests unitaires pour l'appel de sub-workflows (core.call_workflow) et la prévention des boucles infinies."""

    async def asyncSetUp(self):
        self.app = MockApp()

    async def test_node_registration(self):
        """Vérifie que core.call_workflow est bien enregistré dans NodeRegistry."""
        from modules.melodi_automation.nodes.registry import NodeRegistry
        node = NodeRegistry.get("core.call_workflow")
        self.assertIsNotNone(node)
        self.assertEqual(node.id, "core.call_workflow")
        self.assertIn("error", [p.id for p in node.outputs])

    async def test_direct_recursion_blocked(self):
        """Vérifie qu'un workflow tentant de s'appeler lui-même est immédiatement bloqué avec le port 'error'."""
        from modules.melodi_automation.nodes.builtin.flow_nodes import CallWorkflowNode

        node = CallWorkflowNode()
        target_id = "wf_direct_123"

        context = {
            "_execution_stack": ["wf_direct_123"],
            "payload": {"amount": 100},
        }
        config = {
            "workflow_id": target_id,
            "max_depth": 5,
        }

        res = await node.execute({"amount": 100}, config, context, self.app)
        self.assertEqual(res.active_ports, ["error"])
        self.assertTrue(res.output_data.get("recursion_detected"))
        self.assertIn("Boucle récursive détectée", res.output_data.get("error", ""))

    async def test_circular_recursion_blocked(self):
        """Vérifie qu'une récursion circulaire A -> B -> A est détectée et bloquée."""
        from modules.melodi_automation.nodes.builtin.flow_nodes import CallWorkflowNode

        node = CallWorkflowNode()
        context = {
            "_execution_stack": ["wf_A", "wf_B"],
            "payload": {"status": "pending"},
        }
        config = {
            "workflow_id": "wf_A",
            "max_depth": 5,
        }

        res = await node.execute({}, config, context, self.app)
        self.assertEqual(res.active_ports, ["error"])
        self.assertTrue(res.output_data.get("recursion_detected"))

    async def test_max_depth_exceeded_blocked(self):
        """Vérifie le blocage lorsque la profondeur maximale est atteinte."""
        from modules.melodi_automation.nodes.builtin.flow_nodes import CallWorkflowNode

        node = CallWorkflowNode()
        context = {
            "_execution_stack": ["w1", "w2", "w3"],
            "payload": {},
        }
        config = {
            "workflow_id": "w4",
            "max_depth": 3,
        }

        res = await node.execute({}, config, context, self.app)
        self.assertEqual(res.active_ports, ["error"])
        self.assertTrue(res.output_data.get("max_depth_exceeded"))

    async def test_target_workflow_not_found(self):
        """Vérifie le comportement quand le sub-workflow demandé n'existe pas en BDD."""
        from modules.melodi_automation.nodes.builtin.flow_nodes import CallWorkflowNode

        node = CallWorkflowNode()
        context = {"_execution_stack": ["wf_parent"], "payload": {}}
        config = {"workflow_id": "non_existent_uuid"}

        with patch("modules.melodi_automation.repositories.workflow_repository.WorkflowRepository.get_workflow_by_id", return_value=None):
            res = await node.execute({}, config, context, self.app)

        self.assertEqual(res.active_ports, ["error"])
        self.assertIn("introuvable", res.output_data.get("error", ""))

    async def test_successful_sub_workflow_execution(self):
        """Vérifie l'exécution synchrone réussie d'un sub-workflow valide."""
        from modules.melodi_automation.nodes.builtin.flow_nodes import CallWorkflowNode

        target_wf = WorkflowModel(
            name="Sub-Workflow Valide",
            active=True,
            version=1,
            trigger_module="core",
            trigger_event="sub",
            nodes=[
                {"id": "t1", "type": "core.trigger_event", "name": "Trigger", "configuration": {}},
                {"id": "s1", "type": "core.set_fields", "name": "Set Result", "configuration": {"fields": [{"key": "result", "value": "sub_done"}]}},
            ],
            connections=[{"source_node": "t1", "source_output": "main", "target_node": "s1"}],
        )
        target_wf.id = "sub_wf_999"

        node = CallWorkflowNode()
        context = {"_execution_stack": ["main_wf"], "payload": {"user": "Alice"}}
        config = {
            "workflow_id": "sub_wf_999",
            "payload_mode": "inherit",
            "wait_for_completion": True,
        }

        with patch("modules.melodi_automation.repositories.workflow_repository.WorkflowRepository.get_workflow_by_id", return_value=target_wf):
            res = await node.execute({"user": "Alice"}, config, context, self.app)

        self.assertEqual(res.active_ports, ["main"])
        self.assertEqual(res.output_data.get("sub_workflow_id"), "sub_wf_999")
        self.assertEqual(res.output_data.get("output", {}).get("result"), "sub_done")


class TestNewDemoNodes(unittest.IsolatedAsyncioTestCase):
    """Tests unitaires pour les 3 nouveaux nœuds de démo (uppercase, vat, weather) avec icônes flexibles."""

    async def asyncSetUp(self):
        self.app = MockApp()

    async def test_uppercase_node_execution(self):
        """Vérifie la conversion en majuscules par l'action du module démo."""
        from modules.melodi_automation_demo.nodes.definitions import DEMO_NODE_DEFINITIONS
        from modules.melodi_automation_demo.services.node_actions import DemoNodeActions

        actions = DemoNodeActions(self.app)
        result = await actions.uppercase({"text": "acme corporation", "output_var": "title_upper"})
        self.assertTrue(DEMO_NODE_DEFINITIONS[2]["icon"].startswith("/"))
        self.assertEqual(result["title_upper"], "ACME CORPORATION")

    async def test_vat_calculator_node_execution(self):
        """Vérifie le calcul de TVA par l'action du module démo."""
        from modules.melodi_automation_demo.nodes.definitions import DEMO_NODE_DEFINITIONS
        from modules.melodi_automation_demo.services.node_actions import DemoNodeActions

        result = await DemoNodeActions(self.app).calculate_vat({"amount_ht": "1000", "vat_rate": "20"})
        self.assertTrue(DEMO_NODE_DEFINITIONS[3]["icon"].startswith("https://"))
        self.assertEqual(result["amount_ht"], 1000.0)
        self.assertEqual(result["vat_rate"], 20.0)
        self.assertEqual(result["vat_amount"], 200.0)
        self.assertEqual(result["total_ttc"], 1200.0)

    async def test_weather_node_execution(self):
        """Vérifie le nœud météo avec mock API httpx (icône système Material 'cloud')."""
        from tempfile import TemporaryDirectory
        from modules.melodi_automation_demo.nodes.definitions import DEMO_NODE_DEFINITIONS
        from modules.melodi_automation_demo.services.node_actions import DemoNodeActions

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json = MagicMock(return_value={
            "current": {
                "temperature_2m": 18.5,
                "relative_humidity_2m": 62,
                "wind_speed_10m": 12.0,
                "wind_direction_10m": 210,
                "weather_code": 1,
                "is_day": 1,
                "time": "2026-10-01T12:00",
            }
        })

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with TemporaryDirectory() as storage_dir:
            self.app.config = {"PATH_DIR_STORAGE": storage_dir}
            config = {"city_name": "Paris", "latitude": "48.8566", "longitude": "2.3522"}
            with patch("httpx.AsyncClient", return_value=mock_client):
                res = await DemoNodeActions(self.app).get_weather(config)

        self.assertEqual(DEMO_NODE_DEFINITIONS[4]["icon"], "cloud")
        self.assertEqual(res["city"], "Paris")
        self.assertEqual(res["temperature"], 18.5)
        self.assertEqual(res["humidity"], 62)
        self.assertEqual(res["wind_direction"], 210)

    async def test_weather_error_uses_error_port_through_module_action(self):
        from tempfile import TemporaryDirectory
        from modules.melodi_automation.nodes.registry import NodeRegistry
        from modules.melodi_automation_demo.nodes.definitions import DEMO_NODE_DEFINITIONS
        from modules.melodi_automation_demo.services.node_actions import DemoNodeActions

        response = MagicMock(status_code=503)
        client = AsyncMock()
        client.get = AsyncMock(return_value=response)
        client.__aenter__.return_value = client
        client.__aexit__.return_value = None

        with TemporaryDirectory() as storage_dir:
            self.app.config = {"PATH_DIR_STORAGE": storage_dir}
            actions = DemoNodeActions(self.app)
            self.app.hook_manager.action.register("melodi_automation_demo", "node_get_weather", actions.get_weather)
            node = NodeRegistry.register_custom_node(DEMO_NODE_DEFINITIONS[4], "melodi_automation_demo")
            config = {
                "module": "melodi_automation_demo",
                "action": "node_get_weather",
                "parameters": {"city_name": "Paris", "save_to_file": False},
            }
            with patch("httpx.AsyncClient", return_value=client):
                result = await node.execute({}, config, {}, self.app)

        self.assertEqual(result.active_ports, ["error"])
        self.assertEqual(result.output_data["status_code"], 503)
        self.assertNotIn("_active_ports", result.output_data)


class TestAdminExecutionsWebController(unittest.IsolatedAsyncioTestCase):
    """Tests unitaires pour la page de journal des exécutions (AutomationWebController.admin_executions)."""

    async def asyncSetUp(self):
        self.app = MockApp()

    async def test_admin_executions_context_and_autoselect(self):
        from modules.melodi_automation.controllers.web import AutomationWebController
        from modules.melodi_automation.repositories.execution_repository import ExecutionRepository

        async with self.app.db.get_session() as session:
            ex1 = await ExecutionRepository.create_execution(
                session=session,
                workflow_id="wf-1",
                workflow_version=1,
                trigger_event="commerce.order.created",
            )
            await ExecutionRepository.update_execution_status(
                session, ex1.id, ExecutionStatus.SUCCESS, duration_ms=120
            )

            ex2 = await ExecutionRepository.create_execution(
                session=session,
                workflow_id="wf-2",
                workflow_version=1,
                trigger_event="commerce.order.paid",
            )
            await ExecutionRepository.update_execution_status(
                session, ex2.id, ExecutionStatus.FAILED, error_message="Erreur de test", duration_ms=50
            )
            await session.commit()

        req = MagicMock()
        req.module.app = self.app
        req.query = {}
        res = MagicMock()
        res.render_page = AsyncMock(return_value="rendered_html")

        result = await AutomationWebController.admin_executions(req, res)
        self.assertEqual(result, "rendered_html")

        call_args = res.render_page.call_args[0]
        page = call_args[0]
        self.assertEqual(page.title, "Journal des Exécutions")

        def find_comp(comp, name):
            if hasattr(comp, "name") and comp.name == name:
                return comp
            if hasattr(comp, "children"):
                for comp_list in comp.children.values():
                    for child in comp_list:
                        found = find_comp(child, name)
                        if found:
                            return found
            return None

        comp = find_comp(page.root_component, "admin_executions")
        self.assertIsNotNone(comp)
        ctx = comp.context
        self.assertEqual(len(ctx["executions"]), 2)
        self.assertIsNotNone(ctx["selected_execution"])
        self.assertIn(ctx["selected_execution"]["id"], (ex1.id, ex2.id))
        self.assertFalse(ctx["is_explicit_selection"])
        self.assertEqual(ctx["current_status"], "all")
        self.assertEqual(ctx["stats"]["total"], 2)

    async def test_admin_executions_with_explicit_id_and_filter(self):
        from modules.melodi_automation.controllers.web import AutomationWebController
        from modules.melodi_automation.repositories.execution_repository import ExecutionRepository

        async with self.app.db.get_session() as session:
            ex1 = await ExecutionRepository.create_execution(
                session=session,
                workflow_id="wf-1",
                workflow_version=1,
                trigger_event="commerce.order.created",
            )
            await session.commit()

        req = MagicMock()
        req.module.app = self.app
        req.query = {"id": str(ex1.id), "status": "failed", "q": "order"}
        res = MagicMock()
        res.render_page = AsyncMock(return_value="rendered_html")

        await AutomationWebController.admin_executions(req, res)

        def find_comp(comp, name):
            if hasattr(comp, "name") and comp.name == name:
                return comp
            if hasattr(comp, "children"):
                for comp_list in comp.children.values():
                    for child in comp_list:
                        found = find_comp(child, name)
                        if found:
                            return found
            return None

        call_args = res.render_page.call_args[0]
        comp = find_comp(call_args[0].root_component, "admin_executions")
        self.assertIsNotNone(comp)
        ctx = comp.context
        self.assertTrue(ctx["is_explicit_selection"])
        self.assertEqual(ctx["selected_id"], ex1.id)
        self.assertEqual(ctx["current_status"], "failed")
        self.assertEqual(ctx["search_query"], "order")


class TestCustomSchemaAndSimulationInterpreter(unittest.IsolatedAsyncioTestCase):
    """Tests pour le type de schéma 'custom' et la simulation temps réel du graphe."""

    async def asyncSetUp(self):
        self.app = MockApp()

    async def test_set_fields_custom_schema_definition(self):
        """Vérifie que SetFieldsNode utilise le type de schéma 'custom'."""
        from modules.melodi_automation.nodes.builtin.data_nodes import SetFieldsNode

        node = SetFieldsNode()
        schema = node.get_schema()
        self.assertIn("fields", schema)
        self.assertIn(schema["fields"]["type"], ("custom", "custum"))
        self.assertTrue(isinstance(schema["fields"].get("default"), list))

    async def test_set_fields_execution_visual_repeater_format(self):
        """Vérifie l'exécution de SetFieldsNode avec le format de tableau visuel (repeater)."""
        from modules.melodi_automation.nodes.builtin.data_nodes import SetFieldsNode

        node = SetFieldsNode()
        input_data = {"subtotal": 100, "customer": "John"}
        config = {
            "mode": "merge",
            "fields": [
                {"key": "total_ttc", "value": "{subtotal} * 1.2", "type": "number"},
                {"key": "is_active", "value": "true", "type": "boolean"},
                {"key": "greeting", "value": "Hello {customer}", "type": "string"},
            ],
        }
        res = await node.execute(input_data, config, {}, self.app)
        self.assertEqual(res.active_ports, ["main"])
        out = res.output_data
        self.assertEqual(out["subtotal"], 100)
        self.assertEqual(out["total_ttc"], 120.0)
        self.assertEqual(out["is_active"], True)
        self.assertEqual(out["greeting"], "Hello John")

    async def test_set_fields_execution_code_flat_dict_format(self):
        """Vérifie l'exécution de SetFieldsNode avec un dictionnaire plat saisi en mode code."""
        from modules.melodi_automation.nodes.builtin.data_nodes import SetFieldsNode

        node = SetFieldsNode()
        input_data = {"base_price": 50}
        config = {
            "mode": "merge",
            "fields": {
                "fixed_discount": 5,
                "label": "Promotion Automne",
            },
        }
        res = await node.execute(input_data, config, {}, self.app)
        out = res.output_data
        self.assertEqual(out["base_price"], 50)
        self.assertEqual(out["fixed_discount"], 5)
        self.assertEqual(out["label"], "Promotion Automne")

    async def test_simulate_graph_in_memory(self):
        """Vérifie que ExecutionEngine.simulate_graph s'exécute en mémoire et extrait les variables."""
        from modules.melodi_automation.services.execution_engine import ExecutionEngine
        from modules.melodi_automation.nodes.registry import NodeRegistry

        nodes = [
            {
                "id": "node_trig",
                "type": "core.trigger_event",
                "name": "Déclencheur",
                "configuration": {"trigger_event": "order.created"},
            },
            {
                "id": "node_set",
                "type": "core.set_fields",
                "name": "Calcul TVA",
                "configuration": {
                    "mode": "merge",
                    "fields": [
                        {"key": "vat", "value": 20, "type": "number"},
                        {"key": "processed", "value": "true", "type": "boolean"},
                    ],
                },
            },
            {
                "id": "node_log",
                "type": "core.logger",
                "name": "Journal",
                "configuration": {"message": "Commande traitée"},
            },
        ]
        connections = [
            {"source_node": "node_trig", "source_output": "main", "target_node": "node_set", "target_input": "main"},
            {"source_node": "node_set", "source_output": "main", "target_node": "node_log", "target_input": "main"},
        ]
        initial_payload = {"order_id": 999, "amount": 500}

        result = await ExecutionEngine.simulate_graph(
            nodes_list=nodes,
            connections_list=connections,
            initial_payload=initial_payload,
            app=self.app,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result["timeline"]), 3)
        self.assertIn("node_set", result["nodes_trace"])
        self.assertIn("node_log", result["nodes_trace"])

        node_set_trace = result["nodes_trace"]["node_set"]
        self.assertEqual(node_set_trace["status"], "success")
        self.assertEqual(node_set_trace["input_data"]["order_id"], 999)
        self.assertEqual(node_set_trace["output_data"]["vat"], 20)

        # Vérification des variables disponibles
        vars_paths = [v["path"] for v in result["available_variables"]]
        self.assertIn("payload.order_id", vars_paths)
        self.assertIn("payload.amount", vars_paths)
        self.assertIn("order_id", vars_paths)
        self.assertIn("steps.node_set.vat", vars_paths)

    async def test_simulate_workflow_api_controller(self):
        """Vérifie le contrôleur d'API pour la route /api/melodi_automation/workflows/simulate."""
        from modules.melodi_automation.controllers.api import AutomationAPIController

        req = MagicMock()
        req.module.app = self.app
        req.json = {
            "nodes": [
                {
                    "id": "node_1",
                    "type": "core.set_fields",
                    "name": "Set Test",
                    "configuration": {"mode": "merge", "fields": [{"key": "status", "value": "ok", "type": "string"}]},
                }
            ],
            "connections": [],
            "initial_payload": {"initial": 123},
        }

        res = MagicMock()
        res.render_json = MagicMock(side_effect=lambda data, status_code=200: (data, status_code))

        out, status = await AutomationAPIController.simulate_workflow(req, res)
        self.assertEqual(status, 200)
        self.assertEqual(out["status"], "success")
    async def test_simulate_graph_branching_and_skipping(self):
        """Vérifie le routage multi-branches et l'omission des branches inactives dans la simulation."""
        from modules.melodi_automation.services.execution_engine import ExecutionEngine

        nodes = [
            {"id": "trig", "type": "core.trigger_event", "name": "Trigger", "configuration": {}},
            {"id": "cond", "type": "core.if_else", "name": "Test Total", "configuration": {
                "logic": "AND",
                "rules": [{"field": "order.total", "operator": ">", "value": "100"}]
            }},
            {"id": "high", "type": "core.set_fields", "name": "High Value", "configuration": {
                "fields": [{"key": "tier", "value": "gold", "type": "string"}]
            }},
            {"id": "low", "type": "core.set_fields", "name": "Low Value", "configuration": {
                "fields": [{"key": "tier", "value": "silver", "type": "string"}]
            }},
        ]
        conns = [
            {"source_node": "trig", "source_output": "main", "target_node": "cond", "target_input": "main"},
            {"source_node": "cond", "source_output": "true", "target_node": "high", "target_input": "main"},
            {"source_node": "cond", "source_output": "false", "target_node": "low", "target_input": "main"},
        ]

        # Cas 1 : total > 100 -> branche 'high' activée, 'low' ignorée (statut skipped)
        res = await ExecutionEngine.simulate_graph(nodes, conns, {"order": {"total": 500}}, app=self.app)
        self.assertEqual(res["status"], "success")
        executed_ids = [item["node_id"] for item in res["timeline"]]
        self.assertIn("high", executed_ids)
        self.assertNotIn("low", executed_ids)
        self.assertEqual(res["nodes_trace"]["high"]["status"], "success")
        self.assertEqual(res["nodes_trace"]["low"]["status"], "skipped")

        # Cas 2 : total <= 100 -> branche 'low' activée, 'high' ignorée (statut skipped)
        res2 = await ExecutionEngine.simulate_graph(nodes, conns, {"order": {"total": 50}}, app=self.app)
        self.assertEqual(res2["status"], "success")
        executed_ids2 = [item["node_id"] for item in res2["timeline"]]
        self.assertIn("low", executed_ids2)
        self.assertNotIn("high", executed_ids2)
        self.assertEqual(res2["nodes_trace"]["low"]["status"], "success")
        self.assertEqual(res2["nodes_trace"]["high"]["status"], "skipped")

    async def test_simulate_graph_predecessor_data_routing_and_step_tracing(self):
        """Vérifie le routage des données entre nœuds connectés, le suivi des entrées/sorties et l'historique des steps."""
        from modules.melodi_automation.services.execution_engine import ExecutionEngine

        nodes = [
            {"id": "n_trig", "type": "core.trigger_event", "name": "Déclencheur Vente", "configuration": {}},
            {
                "id": "n_vat",
                "type": "core.set_fields",
                "name": "Calcul TVA",
                "configuration": {
                    "mode": "merge",
                    "fields": [
                        {"key": "vat_rate", "value": 0.2, "type": "number"},
                        {"key": "total_ttc", "value": 120, "type": "number"},
                    ],
                },
            },
            {
                "id": "n_log",
                "type": "core.logger",
                "name": "Journalisation",
                "configuration": {"message": "Finalisé"},
            },
        ]
        conns = [
            {"source_node": "n_trig", "source_output": "main", "target_node": "n_vat", "target_input": "main"},
            {"source_node": "n_vat", "source_output": "main", "target_node": "n_log", "target_input": "main"},
        ]
        initial_payload = {"raw_price": 100, "customer": "Byt3Lab"}

        res = await ExecutionEngine.simulate_graph(nodes, conns, initial_payload, app=self.app)

        self.assertEqual(res["status"], "success")
        self.assertIn("nodes_trace", res)

        # 1. Vérification du nœud n_vat
        vat_trace = res["nodes_trace"]["n_vat"]
        self.assertEqual(vat_trace["status"], "success")
        self.assertEqual(vat_trace["input_data"]["raw_price"], 100)
        self.assertEqual(vat_trace["output_data"]["total_ttc"], 120)
        self.assertEqual(vat_trace["output_data"]["vat_rate"], 0.2)

        # Input variables de n_vat : input.raw_price et raw_price
        vat_in_paths = [v["path"] for v in vat_trace["input_variables"]]
        self.assertIn("input.raw_price", vat_in_paths)
        self.assertIn("raw_price", vat_in_paths)

        # Output variables de n_vat : steps.n_vat.total_ttc
        vat_out_paths = [v["path"] for v in vat_trace["output_variables"]]
        self.assertIn("steps.n_vat.total_ttc", vat_out_paths)

        # 2. Vérification du nœud n_log (réception des données du prédécesseur n_vat)
        log_trace = res["nodes_trace"]["n_log"]
        self.assertEqual(log_trace["status"], "success")
        self.assertEqual(log_trace["input_data"]["total_ttc"], 120)
        self.assertEqual(log_trace["input_data"]["vat_rate"], 0.2)

        # Vérification de l'historique des étapes précédentes (preceding_steps)
        self.assertIn("n_trig", log_trace["preceding_steps"])
        self.assertIn("n_vat", log_trace["preceding_steps"])
        self.assertEqual(log_trace["preceding_steps"]["n_vat"]["name"], "Calcul TVA")
        self.assertEqual(log_trace["preceding_steps"]["n_vat"]["output"]["total_ttc"], 120)

        # 3. Vérification des catégories des available_variables
        categories = {v["category"] for v in res["available_variables"]}
        self.assertIn("payload", categories)
        self.assertIn("steps", categories)
        self.assertIn("context", categories)

    async def test_condition_engine_resolve_path_input_and_context(self):
        """Vérifie la résolution des chemins avec préfixes 'input.' et 'context.' dans ConditionEngine."""
        from modules.melodi_automation.services.condition_engine import ConditionEngine

        context = {
            "payload": {"order": {"id": 456}},
            "steps": {"node_prev": {"calculated_score": 98}},
            "input": {"current_user": {"role": "admin", "department": "IT"}},
            "context": {"env": "staging", "cluster_id": "us-east-1"},
            "timestamp": 1728000000,
        }

        # Préfixe input.
        val_input_role = ConditionEngine.resolve_path(context, "input.current_user.role")
        self.assertEqual(val_input_role, "admin")

        val_input_dept = ConditionEngine.resolve_path(context, "input.current_user.department")
        self.assertEqual(val_input_dept, "IT")

        # Préfixe context.
        val_ctx_env = ConditionEngine.resolve_path(context, "context.env")
        self.assertEqual(val_ctx_env, "staging")

        val_ctx_time = ConditionEngine.resolve_path(context, "context.timestamp")
        self.assertEqual(val_ctx_time, 1728000000)

        # Préfixe payload. et steps.
        self.assertEqual(ConditionEngine.resolve_path(context, "payload.order.id"), 456)
        self.assertEqual(ConditionEngine.resolve_path(context, "steps.node_prev.calculated_score"), 98)


class TestTriggerPayloadValidationAndErrorRouting(unittest.IsolatedAsyncioTestCase):
    """Vérifie la validation de schéma des déclencheurs et le routage vers le port error."""

    def setUp(self):
        self.app = MagicMock()
        self.app.db = MagicMock()

    def test_payload_validator_permissive_mode(self):
        """Vérifie que le mode permissif 'any' accepte n'importe quelle donnée sans erreur."""
        from modules.melodi_automation.services.payload_validator import PayloadValidator

        # Données diverses et schémas divers
        is_ok, errors = PayloadValidator.validate({"random": 123}, [], validation_mode="any")
        self.assertTrue(is_ok)
        self.assertEqual(errors, [])

        is_ok2, errors2 = PayloadValidator.validate(None, [{"key": "id", "type": "number"}], validation_mode="any")
        self.assertTrue(is_ok2)
        self.assertEqual(errors2, [])

    def test_payload_validator_strict_type_and_required_checks(self):
        """Vérifie le contrôle des champs obligatoires et des types en mode strict."""
        from modules.melodi_automation.services.payload_validator import PayloadValidator

        schema = [
            {"key": "order_id", "type": "number", "required": True},
            {"key": "customer_name", "type": "string", "required": True},
            {"key": "is_vip", "type": "boolean", "required": False},
        ]

        # Cas valide
        valid_payload = {"order_id": 105, "customer_name": "Alice", "is_vip": True}
        is_ok, errs = PayloadValidator.validate(valid_payload, schema, validation_mode="strict")
        self.assertTrue(is_ok)
        self.assertEqual(len(errs), 0)

        # Cas champ manquant
        missing_payload = {"customer_name": "Alice"}
        is_ok_m, errs_m = PayloadValidator.validate(missing_payload, schema, validation_mode="strict")
        self.assertFalse(is_ok_m)
        self.assertEqual(errs_m[0]["code"], "missing_field")
        self.assertEqual(errs_m[0]["field"], "order_id")

        # Cas type incorrect (order_id est une chaîne au lieu d'un nombre)
        bad_type_payload = {"order_id": "pas_un_nombre", "customer_name": "Alice"}
        is_ok_t, errs_t = PayloadValidator.validate(bad_type_payload, schema, validation_mode="strict")
        self.assertFalse(is_ok_t)
        self.assertEqual(errs_t[0]["code"], "invalid_type")
        self.assertEqual(errs_t[0]["expected_type"], "number")

    def test_payload_validator_nested_fields_and_extra_fields(self):
        """Vérifie le support des clés imbriquées (pointées) et de allow_extra_fields."""
        from modules.melodi_automation.services.payload_validator import PayloadValidator

        schema = [
            {"key": "order.id", "type": "number", "required": True},
            {"key": "order.customer.email", "type": "string", "required": True},
        ]

        payload_ok = {
            "order": {
                "id": 999,
                "customer": {"email": "test@melodi.local"},
            }
        }
        is_ok, errs = PayloadValidator.validate(payload_ok, schema, validation_mode="strict")
        self.assertTrue(is_ok)

        # Rejet des clés imprévues avec allow_extra_fields=False
        payload_extra = {
            "order": {"id": 999, "customer": {"email": "test@melodi.local"}},
            "unauthorized_field": "hack",
        }
        is_ok_extra, errs_extra = PayloadValidator.validate(
            payload_extra, schema, validation_mode="strict", allow_extra_fields=False
        )
        self.assertFalse(is_ok_extra)
        self.assertEqual(errs_extra[0]["code"], "unexpected_field")
        self.assertEqual(errs_extra[0]["field"], "unauthorized_field")

    async def test_event_trigger_execution_main_vs_error_port(self):
        """Vérifie que EventTriggerNode active le port main si valide et error si non conforme."""
        from modules.melodi_automation.nodes.builtin.trigger_nodes import EventTriggerNode

        node = EventTriggerNode()
        # Vérification de la présence des 2 ports de sortie
        out_port_ids = [p.id for p in node.outputs]
        self.assertIn("main", out_port_ids)
        self.assertIn("error", out_port_ids)

        config_strict = {
            "validation_mode": "strict",
            "payload_schema": [{"key": "total", "type": "number", "required": True}],
        }

        # 1. Payload valide -> Port main
        ctx_valid = {"payload": {"total": 500}}
        res_valid = await node.execute(None, config_strict, ctx_valid, self.app)
        self.assertEqual(res_valid.active_ports, ["main"])
        self.assertEqual(res_valid.output_data["total"], 500)

        # 2. Payload invalide -> Port error
        ctx_invalid = {"payload": {"total": "non_numerique"}}
        res_invalid = await node.execute(None, config_strict, ctx_invalid, self.app)
        self.assertEqual(res_invalid.active_ports, ["error"])
        self.assertIn("validation_errors", res_invalid.output_data)
        self.assertEqual(len(res_invalid.output_data["validation_errors"]), 1)

    async def test_webhook_trigger_execution_main_vs_error_port(self):
        """Vérifie que WebhookTriggerNode active le port main si valide et error si non conforme."""
        from modules.melodi_automation.nodes.builtin.trigger_nodes import WebhookTriggerNode

        node = WebhookTriggerNode()
        out_port_ids = [p.id for p in node.outputs]
        self.assertIn("main", out_port_ids)
        self.assertIn("error", out_port_ids)

        config_strict = {
            "validation_mode": "strict",
            "payload_schema": [{"key": "webhook_event", "type": "string", "required": True}],
        }

        # Invalide (champ manquant)
        ctx_invalid = {"payload": {}}
        res_inv = await node.execute(None, config_strict, ctx_invalid, self.app)
        self.assertEqual(res_inv.active_ports, ["error"])
        self.assertIn("validation_errors", res_inv.output_data)

    async def test_simulate_graph_trigger_error_port_routing(self):
        """Vérifie que simulate_graph emprunte la branche connectée au port error et ignore la branche main."""
        from modules.melodi_automation.services.execution_engine import ExecutionEngine

        nodes = [
            {
                "id": "trig",
                "type": "core.trigger_event",
                "name": "Déclencheur",
                "configuration": {
                    "validation_mode": "strict",
                    "payload_schema": [{"key": "order_id", "type": "number", "required": True}],
                },
            },
            {
                "id": "step_ok",
                "type": "core.logger",
                "name": "Succès Validation",
                "configuration": {"message": "Tout est bon"},
            },
            {
                "id": "step_err",
                "type": "core.logger",
                "name": "Échec Validation",
                "configuration": {"message": "Alerte erreur"},
            },
        ]
        connections = [
            {"source_node": "trig", "source_output": "main", "target_node": "step_ok", "target_input": "main"},
            {"source_node": "trig", "source_output": "error", "target_node": "step_err", "target_input": "main"},
        ]

        # Cas 1 : Payload conforme -> step_ok exécuté, step_err ignoré
        res_ok = await ExecutionEngine.simulate_graph(
            nodes, connections, {"order_id": 100}, app=self.app
        )
        self.assertEqual(res_ok["status"], "success")
        self.assertEqual(res_ok["nodes_trace"]["step_ok"]["status"], "success")
        self.assertEqual(res_ok["nodes_trace"]["step_err"]["status"], "skipped")
        self.assertEqual(res_ok["nodes_trace"]["trig"]["active_ports"], ["main"])

        # Cas 2 : Payload non conforme -> step_err exécuté, step_ok ignoré
        res_err = await ExecutionEngine.simulate_graph(
            nodes, connections, {"order_id": "pas_un_nombre"}, app=self.app
        )
        self.assertEqual(res_err["status"], "success")
        self.assertEqual(res_err["nodes_trace"]["step_err"]["status"], "success")
        self.assertEqual(res_err["nodes_trace"]["step_ok"]["status"], "skipped")
        self.assertEqual(res_err["nodes_trace"]["trig"]["active_ports"], ["error"])
        # Vérifier que step_err a bien reçu le rapport d'erreurs en entrée
        err_input = res_err["nodes_trace"]["step_err"]["input_data"]
        self.assertIn("validation_errors", err_input)
        self.assertEqual(err_input["validation_errors"][0]["field"], "order_id")

    def test_payload_validator_apply_defaults(self):
        """Vérifie l'injection et le typage automatique des valeurs par défaut."""
        from modules.melodi_automation.services.payload_validator import PayloadValidator

        schema = [
            {"key": "currency", "type": "string", "default": "EUR", "required": True},
            {"key": "quantity", "type": "number", "default": "5", "required": True},
            {"key": "is_active", "type": "boolean", "default": "true", "required": False},
            {"key": "customer.country", "type": "string", "default": "FR", "required": False},
        ]

        # 1. Payload vide : toutes les valeurs par défaut doivent être injectées
        enriched, applied = PayloadValidator.apply_defaults({}, schema)
        self.assertEqual(enriched["currency"], "EUR")
        self.assertEqual(enriched["quantity"], 5)
        self.assertEqual(enriched["is_active"], True)
        self.assertEqual(enriched["customer"]["country"], "FR")
        self.assertIn("currency", applied)
        self.assertIn("quantity", applied)

        # 2. Payload avec valeurs existantes : ne doit pas écraser les valeurs fournies
        existing_payload = {"currency": "USD", "quantity": 10, "customer": {"country": "DE"}}
        enriched2, applied2 = PayloadValidator.apply_defaults(existing_payload, schema)
        self.assertEqual(enriched2["currency"], "USD")
        self.assertEqual(enriched2["quantity"], 10)
        self.assertEqual(enriched2["customer"]["country"], "DE")
        # Seul is_active a été injecté
        self.assertEqual(enriched2["is_active"], True)
        self.assertEqual(applied2, {"is_active": True})

    def test_payload_validator_strict_mode_with_defaults(self):
        """Vérifie qu'un champ obligatoire avec valeur par défaut réussit la validation stricte même si omis."""
        from modules.melodi_automation.services.payload_validator import PayloadValidator

        schema = [
            {"key": "required_with_default", "type": "string", "required": True, "default": "VALEUR_DEFAUT"},
            {"key": "required_without_default", "type": "number", "required": True},
        ]

        # Payload omettant required_with_default mais fournissant required_without_default
        payload = {"required_without_default": 42}
        is_ok, errors, enriched = PayloadValidator.apply_defaults_and_validate(
            payload, schema, validation_mode="strict"
        )
        self.assertTrue(is_ok)
        self.assertEqual(len(errors), 0)
        self.assertEqual(enriched["required_with_default"], "VALEUR_DEFAUT")

        # Payload omettant les deux : doit échouer uniquement sur required_without_default
        payload_empty = {}
        is_ok2, errors2, enriched2 = PayloadValidator.apply_defaults_and_validate(
            payload_empty, schema, validation_mode="strict"
        )
        self.assertFalse(is_ok2)
        self.assertEqual(len(errors2), 1)
        self.assertEqual(errors2[0]["field"], "required_without_default")
        # Mais enriched2 a bien reçu la valeur par défaut du premier champ
        self.assertEqual(enriched2["required_with_default"], "VALEUR_DEFAUT")

    async def test_trigger_node_execution_applies_defaults_to_output_and_context(self):
        """Vérifie que EventTriggerNode enrichit le payload de ses valeurs par défaut avant diffusion."""
        from modules.melodi_automation.nodes.builtin.trigger_nodes import EventTriggerNode

        node = EventTriggerNode()
        config = {
            "validation_mode": "strict",
            "payload_schema": [
                {"key": "amount", "type": "number", "required": True, "default": 100},
                {"key": "currency", "type": "string", "required": True, "default": "XAF"},
            ],
            # test_payload défini pour le build
            "test_payload": {"amount": 999},
        }

        # En production, un événement arrive avec payload vide
        context = {"payload": {}}
        res = await node.execute(None, config, context, self.app)

        self.assertEqual(res.active_ports, ["main"])
        self.assertEqual(res.output_data["amount"], 100)
        self.assertEqual(res.output_data["currency"], "XAF")
        # Vérifie que context['payload'] a bien été enrichi
        self.assertEqual(context["payload"]["amount"], 100)
        self.assertEqual(context["payload"]["currency"], "XAF")

    async def test_build_vs_prod_isolation(self):
        """Vérifie l'étanchéité stricte : le test_payload est ignoré en production au profit du vrai événement."""
        from modules.melodi_automation.services.execution_engine import ExecutionEngine
        from modules.melodi_automation.models.automation_models import WorkflowModel

        # Workflow configuré avec un test_payload dans son nœud déclencheur
        wf = WorkflowModel(
            id=123,
            name="Workflow Test Iso",
            nodes=[
                {
                    "id": "trig_iso",
                    "type": "core.trigger_event",
                    "configuration": {
                        "validation_mode": "any",
                        "test_payload": {"secret_test_value": "DONNEE_DE_TEST_BUILDER"},
                    },
                },
                {
                    "id": "log_iso",
                    "type": "core.logger",
                    "configuration": {"message": "Reçu: {payload.source}"},
                },
            ],
            connections=[
                {"source_node": "trig_iso", "source_output": "main", "target_node": "log_iso", "target_input": "main"}
            ],
            active=True,
        )

        # Session mockée pour ExecutionRepository
        mock_session = AsyncMock()
        mock_exec = MagicMock()
        mock_exec.id = 9999
        mock_session.flush = AsyncMock()
        mock_session.commit = AsyncMock()

        with patch("modules.melodi_automation.repositories.execution_repository.ExecutionRepository.create_execution", return_value=mock_exec), \
             patch("modules.melodi_automation.repositories.execution_repository.ExecutionRepository.update_execution_status", return_value=None), \
             patch("modules.melodi_automation.repositories.execution_repository.ExecutionRepository.create_log", return_value=None):

            self.app.db.get_session.return_value.__aenter__.return_value = mock_session

            # Événement de production réel
            prod_context = {
                "payload": {"source": "EVENEMENT_REEL_PRODUCTION", "id": 555},
                "event": {"module": "commerce", "name": "order.paid"},
            }

            res = await ExecutionEngine.execute(wf, prod_context, self.app)

            self.assertEqual(res["status"], "success")
            # Le résultat dans steps['trig_iso'] DOIT contenir le vrai payload de prod et JAMAIS test_payload
            trig_output = prod_context["steps"]["trig_iso"]
            self.assertEqual(trig_output["source"], "EVENEMENT_REEL_PRODUCTION")
            self.assertNotIn("secret_test_value", trig_output)


class TestN8nStyleAutomationImprovements(unittest.IsolatedAsyncioTestCase):
    """
    Tests de vérification des améliorations inspirées de n8n :
    - HttpRequestNode avancé (Query Params, Headers Key/Value, API Key auth, formats)
    - WebhookTriggerNode sécurisé (Méthodes GET/POST, protection par Header Secret et Query Secret)
    - Exécution unitaire de nœud (execute_single_node) avec détection et badges de variables
    - Inférence précise des types de variables (string, number, boolean, array, object)
    """

    def setUp(self):
        self.app = MagicMock()
        self.app.db = MagicMock()
        mock_session = AsyncMock()
        self.app.db.get_session.return_value.__aenter__.return_value = mock_session

    async def test_http_request_node_advanced_query_headers_auth(self):
        """Vérifie que HttpRequestNode résout correctement les Query params, les Headers et l'auth Bearer/API Key."""
        node = HttpRequestNode()
        config = {
            "method": "GET",
            "url": "https://api.example.com/items",
            "query_params": [
                {"key": "search", "value": "{order.keyword}"},
                {"key": "limit", "value": "10"},
            ],
            "headers_mode": "key_value",
            "headers_key_value": [
                {"key": "X-Custom-Trace", "value": "trace-{order.id}"},
            ],
            "auth_type": "bearer",
            "auth_token": "my-secret-jwt-token",
            "timeout": 15,
            "fail_on_error": True,
        }
        context = {
            "order": {"id": "12345", "keyword": "laptop"}
        }

        # Mock de httpx.AsyncClient.request
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"results": [{"id": 1, "name": "Laptop Pro"}]}
        mock_resp.headers = {"content-type": "application/json"}
        mock_resp.url = "https://api.example.com/items?search=laptop&limit=10"

        with patch("httpx.AsyncClient.request", new_callable=AsyncMock) as mock_request:
            mock_request.return_value = mock_resp
            res = await node.execute({}, config, context, self.app)

            self.assertEqual(res.active_ports, ["main"])
            self.assertEqual(res.output_data["status_code"], 200)
            self.assertEqual(res.output_data["data"]["results"][0]["name"], "Laptop Pro")

            # Vérifier l'appel à request
            call_kwargs = mock_request.call_args.kwargs
            self.assertEqual(call_kwargs["params"], {"search": "laptop", "limit": "10"})
            self.assertEqual(call_kwargs["headers"]["X-Custom-Trace"], "trace-12345")
            self.assertEqual(call_kwargs["headers"]["Authorization"], "Bearer my-secret-jwt-token")

    async def test_webhook_trigger_node_get_method_and_header_security(self):
        """Vérifie le déclencheur webhook avec méthode GET et protection par Header Secret."""
        node = WebhookTriggerNode()

        # 1. Cas rejet : mauvais secret
        config_protected = {
            "method": "GET",
            "security_mode": "header_secret",
            "security_header_name": "X-Webhook-Secret",
            "security_header_value": "super_secret_token",
            "validation_mode": "any",
        }
        context_unauthorized = {
            "webhook": {
                "method": "GET",
                "headers": {"x-webhook-secret": "mauvais_secret"},
                "query": {"user_id": "99"},
            },
            "payload": {"user_id": "99"},
        }
        res_fail = await node.execute(None, config_protected, context_unauthorized, self.app)
        self.assertIn("error", res_fail.active_ports)
        self.assertIn("Accès refusé", res_fail.output_data.get("error", ""))

        # 2. Cas succès : secret valide et méthode GET
        context_authorized = {
            "webhook": {
                "method": "GET",
                "headers": {"x-webhook-secret": "super_secret_token"},
                "query": {"user_id": "99", "status": "active"},
            },
            "payload": {"user_id": "99", "status": "active"},
        }
        res_ok = await node.execute(None, config_protected, context_authorized, self.app)
        self.assertEqual(res_ok.active_ports, ["main"])
        self.assertEqual(res_ok.output_data["user_id"], "99")
        self.assertIn("$request", context_authorized)
        self.assertEqual(context_authorized["$request"]["method"], "GET")

    async def test_webhook_trigger_node_method_restriction(self):
        """Vérifie que le webhook rejette les requêtes avec une méthode HTTP non autorisée."""
        node = WebhookTriggerNode()
        config = {
            "method": "POST",
            "security_mode": "none",
            "validation_mode": "any",
        }
        context_get = {
            "webhook": {"method": "GET", "headers": {}, "query": {}},
            "payload": {"test": True},
        }
        res = await node.execute(None, config, context_get, self.app)
        self.assertIn("error", res.active_ports)
        self.assertIn("Méthode HTTP non autorisée", res.output_data.get("error", ""))

    async def test_single_node_test_execution_and_type_extraction(self):
        """Vérifie l'exécution unitaire de nœud (execute_single_node) et l'extraction précise des types n8n."""
        node_config = {
            "fields": [
                {"key": "product_name", "value": "MacBook", "type": "string"},
                {"key": "price", "value": 1299.99, "type": "number"},
                {"key": "in_stock", "value": True, "type": "boolean"},
                {"key": "tags", "value": ["apple", "laptop"], "type": "json"},
            ]
        }
        res = await ExecutionEngine.execute_single_node(
            node_id="test_node_42",
            node_type="core.set_fields",
            node_config=node_config,
            input_data={"initial": "data"},
            context={},
            app=self.app,
        )

        self.assertEqual(res["status"], "success")
        self.assertEqual(res["node_id"], "test_node_42")
        out_vars = {v["name"]: v for v in res["output_variables"]}

        self.assertIn("product_name", out_vars)
        self.assertEqual(out_vars["product_name"]["type"], "string")

        self.assertIn("price", out_vars)
        self.assertEqual(out_vars["price"]["type"], "number")

        self.assertIn("in_stock", out_vars)
        self.assertEqual(out_vars["in_stock"]["type"], "boolean")

        self.assertIn("tags", out_vars)
        self.assertEqual(out_vars["tags"]["type"], "array")

    async def test_conditional_schema_and_sections_metadata(self):
        """Vérifie que les nœuds déclarent des sections et des règles conditionnelles display_if."""
        http_node = HttpRequestNode()
        http_sections = http_node.get_sections()
        self.assertTrue(len(http_sections) >= 5)
        section_ids = [s["id"] for s in http_sections]
        self.assertIn("general", section_ids)
        self.assertIn("auth", section_ids)
        self.assertIn("body", section_ids)
        self.assertIn("advanced", section_ids)

        http_schema = http_node.get_schema()
        # Vérifier la présence de section et display_if
        self.assertEqual(http_schema["auth_token"].get("section"), "auth")
        self.assertEqual(http_schema["auth_token"].get("display_if"), {"field": "auth_type", "operator": "==", "value": "bearer"})
        self.assertEqual(http_schema["body_type"].get("section"), "body")
        self.assertEqual(http_schema["body_type"].get("display_if"), {"field": "method", "operator": "in", "value": ["POST", "PUT", "PATCH", "DELETE"]})
        self.assertEqual(http_schema["max_retries"].get("section"), "advanced")
        self.assertEqual(http_schema["max_retries"].get("display_if"), {"field": "retry_on_failure", "operator": "==", "value": True})

        webhook_node = WebhookTriggerNode()
        webhook_sections = webhook_node.get_sections()
        self.assertTrue(len(webhook_sections) >= 3)
        wh_section_ids = [s["id"] for s in webhook_sections]
        self.assertIn("security", wh_section_ids)
        self.assertIn("validation", wh_section_ids)

        wh_schema = webhook_node.get_schema()
        self.assertEqual(wh_schema["security_header_name"].get("section"), "security")
        self.assertEqual(wh_schema["security_header_name"].get("display_if"), {"field": "security_mode", "operator": "==", "value": "header_secret"})
        self.assertEqual(wh_schema["payload_schema"].get("section"), "validation")
        self.assertEqual(wh_schema["payload_schema"].get("display_if"), {"field": "validation_mode", "operator": "==", "value": "strict"})

        # Vérifier l'exportation dans to_dict()
        node_dict = http_node.to_dict()
        self.assertIn("sections", node_dict)
        self.assertEqual(len(node_dict["sections"]), len(http_sections))

    async def test_custom_types_extended_primitives_and_nested_validation(self):
        """Test des types primitifs étendus (integer, email, date) et des types personnalisés imbriqués."""
        custom_types = [
            {
                "id": "type_address",
                "name": "Address",
                "label": "Adresse",
                "fields": [
                    {"key": "street", "type": "string", "required": True},
                    {"key": "zip_code", "type": "string", "required": False, "default": "75000"},
                    {"key": "city", "type": "string", "required": True},
                ]
            },
            {
                "id": "type_customer",
                "name": "Customer",
                "label": "Client",
                "fields": [
                    {"key": "id", "type": "string", "required": True},
                    {"key": "email", "type": "email", "required": True},
                    {"key": "age", "type": "integer", "required": True},
                    {"key": "address", "type": "custom", "custom_type": "Address", "required": True},
                ]
            }
        ]

        schema = [
            {"key": "order_id", "type": "string", "required": True},
            {"key": "customer", "type": "custom", "custom_type": "Customer", "required": True},
        ]

        # Cas 1 : Payload valide avec type personnalisé imbriqué
        valid_payload = {
            "order_id": "ORD-123",
            "customer": {
                "id": "CUST-1",
                "email": "client@example.com",
                "age": 28,
                "address": {
                    "street": "10 Rue de la Paix",
                    "city": "Paris"
                }
            }
        }

        is_valid, errors, enriched = PayloadValidator.apply_defaults_and_validate(
            payload=valid_payload,
            schema_definition=schema,
            validation_mode="strict",
            custom_types=custom_types,
        )
        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        # Vérifier que le défaut 'zip_code' de Address a été injecté
        self.assertEqual(enriched["customer"]["address"]["zip_code"], "75000")

        # Cas 2 : Erreur de sous-champ dans le type imbriqué (email invalide, âge non entier, ville manquante)
        invalid_payload = {
            "order_id": "ORD-123",
            "customer": {
                "id": "CUST-1",
                "email": "adresse_pas_un_email",
                "age": "trente",
                "address": {
                    "street": "10 Rue de la Paix"
                    # missing city
                }
            }
        }

        is_valid_inv, errors_inv = PayloadValidator.validate(
            payload=invalid_payload,
            schema_definition=schema,
            validation_mode="strict",
            custom_types=custom_types,
        )
        self.assertFalse(is_valid_inv)
        err_fields = [e["field"] for e in errors_inv]
        self.assertIn("customer.email", err_fields)
        self.assertIn("customer.age", err_fields)
        self.assertIn("customer.address.city", err_fields)

    async def test_custom_types_array_of_structs_validation(self):
        """Test de validation d'une liste d'objets d'un type personnalisé."""
        custom_types = [
            {
                "id": "type_item",
                "name": "OrderItem",
                "fields": [
                    {"key": "sku", "type": "string", "required": True},
                    {"key": "quantity", "type": "integer", "required": True},
                    {"key": "price", "type": "number", "required": True},
                ]
            }
        ]

        schema = [
            {"key": "items", "type": "array", "item_type": "OrderItem", "required": True}
        ]

        # Valide
        payload_ok = {
            "items": [
                {"sku": "PROD-1", "quantity": 2, "price": 19.99},
                {"sku": "PROD-2", "quantity": 1, "price": 49.50},
            ]
        }
        is_ok, errs = PayloadValidator.validate(payload_ok, schema, "strict", custom_types=custom_types)
        self.assertTrue(is_ok)

        # Invalide (quantité flottante ou prix manquant au 2ème élément)
        payload_bad = {
            "items": [
                {"sku": "PROD-1", "quantity": 2, "price": 19.99},
                {"sku": "PROD-2", "quantity": "non_nombre"},
            ]
        }
        is_bad, errs_bad = PayloadValidator.validate(payload_bad, schema, "strict", custom_types=custom_types)
        self.assertFalse(is_bad)
        bad_fields = [e["field"] for e in errs_bad]
        self.assertIn("items[1].quantity", bad_fields)
        self.assertIn("items[1].price", bad_fields)

    async def test_workflow_custom_types_persistence_export_import(self):
        """Test que custom_types est correctement persisté, versionné, exporté et réimporté."""
        custom_types_data = [
            {
                "id": "type_product",
                "name": "Product",
                "fields": [
                    {"key": "id", "type": "string", "required": True},
                    {"key": "title", "type": "string", "required": True},
                ]
            }
        ]

        app = MockApp()
        service = AutomationService(app)
        wf = await service.create_workflow(
            name="Workflow avec Types Personnalisés",
            description="Test structs",
            trigger_module="commerce",
            trigger_event="product.created",
            nodes=[],
            connections=[],
            custom_types=custom_types_data,
        )

        self.assertEqual(len(wf.custom_types), 1)
        self.assertEqual(wf.custom_types[0]["name"], "Product")
        self.assertEqual(wf.to_dict()["custom_types"][0]["name"], "Product")

        # Test mise à jour
        new_types = list(wf.custom_types) + [{
            "id": "type_category",
            "name": "Category",
            "fields": [{"key": "name", "type": "string", "required": True}]
        }]
        updated_wf = await service.update_workflow(wf.id, custom_types=new_types)
        self.assertEqual(len(updated_wf.custom_types), 2)
        self.assertEqual(updated_wf.version, 2)

        # Simulation avec custom_types
        sim_res = await ExecutionEngine.simulate_graph(
            nodes_list=[],
            connections_list=[],
            initial_payload={"test": 123},
            custom_types=new_types,
            app=app,
        )
        self.assertEqual(sim_res["status"], "success")




class TestTriggerPayloadValidationAndI18n(unittest.IsolatedAsyncioTestCase):
    """Tests pour le validateur de payload des déclencheurs, le multilangue (i18n) et le routage des erreurs."""

    async def test_payload_validator_missing_required_fields_and_empty_payload(self):
        """Vérifie qu'un payload vide ou incomplet échoue lorsque des champs sont requis."""
        schema = [
            {"key": "order_id", "type": "integer", "required": True},
            {"key": "customer_email", "type": "email", "required": True},
        ]

        # 1. Payload vide
        is_valid, errors = PayloadValidator.validate({}, schema, validation_mode="strict")
        self.assertFalse(is_valid)
        self.assertEqual(len(errors), 2)
        error_fields = [e["field"] for e in errors]
        self.assertIn("order_id", error_fields)
        self.assertIn("customer_email", error_fields)

        # 2. Payload partiel
        is_valid, errors = PayloadValidator.validate({"order_id": 101}, schema, validation_mode="strict")
        self.assertFalse(is_valid)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["field"], "customer_email")

        # 3. Payload complet et valide
        is_valid, errors = PayloadValidator.validate(
            {"order_id": 101, "customer_email": "test@example.com"},
            schema,
            validation_mode="strict"
        )
        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)

    async def test_payload_validator_type_coercion_and_mismatches(self):
        """Vérifie le typage strict et la conversion des types de base."""
        schema = [
            {"key": "quantity", "type": "integer", "required": True},
            {"key": "price", "type": "float", "required": True},
            {"key": "is_active", "type": "boolean", "required": True},
            {"key": "email", "type": "email", "required": True},
        ]

        # Invalide : type non convertible
        bad_payload = {
            "quantity": "non_entier",
            "price": "non_flottant",
            "is_active": "oui",
            "email": "not-an-email",
        }
        is_valid, errors = PayloadValidator.validate(bad_payload, schema, validation_mode="strict")
        self.assertFalse(is_valid)
        error_fields = [e["field"] for e in errors]
        self.assertIn("quantity", error_fields)
        self.assertIn("price", error_fields)
        self.assertIn("email", error_fields)

        # Valide avec types appropriés et coercion
        self.assertEqual(PayloadValidator.coerce_value("42", "integer"), 42)
        self.assertEqual(PayloadValidator.coerce_value("19.99", "float"), 19.99)
        self.assertIs(PayloadValidator.coerce_value("true", "boolean"), True)

        valid_payload = {
            "quantity": 42,
            "price": 19.99,
            "is_active": True,
            "email": "contact@example.com",
        }
        is_valid, errors, clean_data = PayloadValidator.apply_defaults_and_validate(
            valid_payload, schema, validation_mode="strict"
        )
        self.assertTrue(is_valid)
        self.assertEqual(clean_data["quantity"], 42)
        self.assertEqual(clean_data["price"], 19.99)
        self.assertIs(clean_data["is_active"], True)

    async def test_payload_validator_extra_fields_enforcement(self):
        """Vérifie le rejet des champs imprévus lorsque allow_extra_fields est False."""
        schema = [
            {"key": "name", "type": "string", "required": True},
        ]
        payload = {"name": "Alice", "hacker_field": "exploit"}

        # Permissif pour extra fields
        is_valid, errs = PayloadValidator.validate(payload, schema, validation_mode="strict", allow_extra_fields=True)
        self.assertTrue(is_valid)

        # Strict pour extra fields
        is_valid, errs = PayloadValidator.validate(payload, schema, validation_mode="strict", allow_extra_fields=False)
        self.assertFalse(is_valid)
        self.assertTrue(any(e["field"] == "hacker_field" for e in errs))

    async def test_payload_validator_multilingual_i18n(self):
        """Vérifie que les messages d'erreur sont correctement traduits en Français et en Anglais."""
        schema = [
            {"key": "amount", "type": "integer", "required": True},
        ]

        # Test en Français
        _, errs_fr = PayloadValidator.validate({}, schema, validation_mode="strict", lang="fr")
        self.assertEqual(len(errs_fr), 1)
        self.assertEqual(errs_fr[0]["message"], "Le champ obligatoire 'amount' est manquant.")

        _, errs_type_fr = PayloadValidator.validate({"amount": "abc"}, schema, validation_mode="strict", lang="fr")
        self.assertIn("doit être de type 'integer'", errs_type_fr[0]["message"])

        # Test en Anglais
        _, errs_en = PayloadValidator.validate({}, schema, validation_mode="strict", lang="en")
        self.assertEqual(len(errs_en), 1)
        self.assertEqual(errs_en[0]["message"], "Mandatory field 'amount' is missing.")

        _, errs_type_en = PayloadValidator.validate({"amount": "abc"}, schema, validation_mode="strict", lang="en")
        self.assertIn("must be of type 'integer'", errs_type_en[0]["message"])

    async def test_trigger_nodes_execution_with_invalid_and_valid_payloads(self):
        """Vérifie que EventTriggerNode et WebhookTriggerNode activent le port 'error' en cas de payload invalide."""
        from modules.melodi_automation.nodes.builtin.trigger_nodes import EventTriggerNode, WebhookTriggerNode

        schema = [
            {"key": "order_id", "type": "integer", "required": True},
        ]
        config = {
            "validation_mode": "strict",
            "payload_schema": schema,
        }

        # EventTriggerNode avec payload invalide {}
        event_node = EventTriggerNode()
        res_bad = await event_node.execute(
            input_data={},
            config=config,
            context={"payload": {}, "lang": "fr"},
            app=MockApp(),
        )
        self.assertEqual(res_bad.active_ports, ["error"])
        self.assertIn("validation_errors", res_bad.output_data)
        self.assertEqual(len(res_bad.output_data["validation_errors"]), 1)
        self.assertEqual(res_bad.output_data["validation_errors"][0]["message"], "Le champ obligatoire 'order_id' est manquant.")

        # EventTriggerNode avec payload valide
        res_good = await event_node.execute(
            input_data={"order_id": 55},
            config=config,
            context={"payload": {"order_id": 55}},
            app=MockApp(),
        )
        self.assertEqual(res_good.active_ports, ["main"])
        self.assertEqual(res_good.output_data["order_id"], 55)

        # WebhookTriggerNode avec payload invalide {}
        webhook_node = WebhookTriggerNode()
        wh_res_bad = await webhook_node.execute(
            input_data={},
            config=config,
            context={"payload": {}, "webhook": {"method": "POST"}, "lang": "en"},
            app=MockApp(),
        )
        self.assertEqual(wh_res_bad.active_ports, ["error"])
        self.assertIn("validation_errors", wh_res_bad.output_data)
        self.assertEqual(wh_res_bad.output_data["validation_errors"][0]["message"], "Mandatory field 'order_id' is missing.")

    async def test_simulation_halts_on_unhandled_trigger_error(self):
        """Vérifie que la simulation échoue proprement si le déclencheur échoue à la validation sans branche error."""
        nodes = [
            {
                "id": "trigger_1",
                "name": "Déclencheur",
                "type": "core.trigger_event",
                "configuration": {
                    "validation_mode": "strict",
                    "payload_schema": [{"key": "required_id", "type": "integer", "required": True}],
                },
            },
            {
                "id": "action_1",
                "name": "Action Suivante",
                "type": "core.logger",
                "configuration": {"message": "Test"},
            },
        ]
        connections = [
            {
                "source_node_id": "trigger_1",
                "source_port": "main",
                "target_node_id": "action_1",
                "target_port": "input",
            }
        ]

        app = MockApp()
        # Simulation avec payload vide {} -> doit échouer
        sim_res = await ExecutionEngine.simulate_graph(
            nodes_list=nodes,
            connections_list=connections,
            initial_payload={},
            app=app,
            lang="fr",
        )
        self.assertEqual(sim_res["status"], "error")
        self.assertIn("trigger_1", sim_res["nodes_trace"])
        self.assertEqual(sim_res["nodes_trace"]["trigger_1"]["status"], "error")
        self.assertEqual(sim_res["nodes_trace"]["trigger_1"]["output_data"]["validation_errors"][0]["field"], "required_id")

        # L'action_1 ne doit PAS avoir été exécutée
        self.assertEqual(sim_res["nodes_trace"]["action_1"]["status"], "skipped")

    async def test_simulation_routes_to_error_port_handler_when_connected(self):
        """Vérifie que si le port 'error' du déclencheur est connecté, l'erreur est routée vers cette branche."""
        nodes = [
            {
                "id": "trigger_1",
                "name": "Déclencheur",
                "type": "core.trigger_event",
                "configuration": {
                    "validation_mode": "strict",
                    "payload_schema": [{"key": "required_id", "type": "integer", "required": True}],
                },
            },
            {
                "id": "error_handler",
                "name": "Gestionnaire d'Erreur",
                "type": "core.logger",
                "configuration": {"message": "Erreur interceptée"},
            },
        ]
        connections = [
            {
                "source_node_id": "trigger_1",
                "source_port": "error",
                "target_node_id": "error_handler",
                "target_port": "main",
            }
        ]

        app = MockApp()
        sim_res = await ExecutionEngine.simulate_graph(
            nodes_list=nodes,
            connections_list=connections,
            initial_payload={},
            app=app,
            lang="fr",
        )
        # La simulation globale doit réussir puisque l'erreur a été gérée par la branche 'error'
        self.assertEqual(sim_res["status"], "success")
        self.assertIn("error_handler", sim_res["nodes_trace"])
        self.assertEqual(sim_res["nodes_trace"]["error_handler"]["status"], "success")

    async def test_execute_single_node_trigger_validation(self):
        """Vérifie que le test unitaire d'étape de nœud retourne un statut error en cas de payload invalide."""
        res = await ExecutionEngine.execute_single_node(
            node_id="test_trigger",
            node_type="core.trigger_event",
            node_config={
                "validation_mode": "strict",
                "payload_schema": [{"key": "token", "type": "string", "required": True}],
            },
            input_data={},
            context={"payload": {}, "lang": "fr"},
            app=MockApp(),
        )
        self.assertEqual(res["status"], "error")
        self.assertIn("validation_errors", res["output_data"])
        self.assertEqual(res["output_data"]["validation_errors"][0]["field"], "token")


class TestSchemaTranslationAndI18n(unittest.IsolatedAsyncioTestCase):
    """Vérifie la traduction déclarative des schémas de nœuds (name_t, description_t, label_t) et des catégories."""

    async def test_node_schema_translation_fr_and_en(self):
        from modules.melodi_automation.nodes.builtin.flow_nodes import IfElseNode, SwitchNode, IteratorNode, CallWorkflowNode
        from modules.melodi_automation.nodes.builtin.data_nodes import SetFieldsNode, CodeTransformNode, LoggerNode
        from modules.melodi_automation.nodes.builtin.integration_nodes import HttpRequestNode
        from modules.melodi_automation.nodes.builtin.trigger_nodes import EventTriggerNode, WebhookTriggerNode

        # 1. Test IfElseNode (name, description, ports, fields, operators options)
        if_node = IfElseNode()
        dict_fr = if_node.to_dict(lang="fr")
        dict_en = if_node.to_dict(lang="en")

        self.assertEqual(dict_fr["name"], "Branchement Si / Sinon (If / Else)")
        self.assertEqual(dict_en["name"], "Branching If / Else")
        self.assertEqual(dict_fr["inputs"][0]["label"], "Entrée")
        self.assertEqual(dict_en["inputs"][0]["label"], "Input")
        self.assertEqual(dict_fr["outputs"][0]["label"], "Vrai (True)")
        self.assertEqual(dict_en["outputs"][0]["label"], "True")
        self.assertEqual(dict_fr["outputs"][1]["label"], "Faux (False)")
        self.assertEqual(dict_en["outputs"][1]["label"], "False")

        # Select options translation
        logic_fr = dict_fr["schema"]["logic"]
        logic_en = dict_en["schema"]["logic"]
        self.assertEqual(logic_fr["options"][0]["label"], "Toutes les règles (ET / AND)")
        self.assertEqual(logic_en["options"][0]["label"], "All rules (AND)")

        # Operators in nested item_schema
        rules_fr = dict_fr["schema"]["rules"]["item_schema"]["operator"]
        rules_en = dict_en["schema"]["rules"]["item_schema"]["operator"]
        self.assertEqual(rules_fr["options"][0]["label"], "Égal à (==)")
        self.assertEqual(rules_en["options"][0]["label"], "Equals (==)")

        # 2. Test HttpRequestNode (sections & fields)
        http_node = HttpRequestNode()
        http_fr = http_node.to_dict(lang="fr")
        http_en = http_node.to_dict(lang="en")

        self.assertEqual(http_fr["name"], "Requête HTTP / Webhook Sortant")
        self.assertEqual(http_en["name"], "HTTP Request / Outgoing Webhook")

        # Sections
        sec_gen_fr = next(s for s in http_fr["sections"] if s["id"] == "general")
        sec_gen_en = next(s for s in http_en["sections"] if s["id"] == "general")
        self.assertEqual(sec_gen_fr["label"], "Paramètres Principaux")
        self.assertEqual(sec_gen_en["label"], "Main Settings")

        # Body type options
        body_type_fr = http_fr["schema"]["body_type"]
        body_type_en = http_en["schema"]["body_type"]
        self.assertEqual(body_type_fr["options"][0]["label"], "JSON (application/json)")
        self.assertEqual(body_type_en["options"][0]["label"], "JSON (application/json)")
        self.assertEqual(body_type_fr["options"][1]["label"], "Multipart / Form-Data (avec fichiers)")
        self.assertEqual(body_type_en["options"][1]["label"], "Multipart / Form-Data (with files)")

        # 3. Test SetFieldsNode
        set_node = SetFieldsNode()
        sf_fr = set_node.to_dict(lang="fr")
        sf_en = set_node.to_dict(lang="en")
        self.assertEqual(sf_fr["name"], "Définir des Variables (Set Fields)")
        self.assertEqual(sf_en["name"], "Set Variables (Set Fields)")
        self.assertEqual(sf_fr["schema"]["mode"]["options"][0]["label"], "Ajouter / Fusionner avec les données existantes")
        self.assertEqual(sf_en["schema"]["mode"]["options"][0]["label"], "Add / Merge with existing data")

    async def test_categories_translation_fr_and_en(self):
        cats_fr = ActionRegistryService.get_categories(lang="fr")
        cats_en = ActionRegistryService.get_categories(lang="en")

        cats_fr_map = {c["id"]: c["name"] for c in cats_fr}
        cats_en_map = {c["id"]: c["name"] for c in cats_en}

        self.assertEqual(cats_fr_map["trigger"], "Déclencheurs")
        self.assertEqual(cats_en_map["trigger"], "Triggers")
        self.assertEqual(cats_fr_map["flow"], "Contrôle de Flux")
        self.assertEqual(cats_en_map["flow"], "Flow Control")
        self.assertEqual(cats_fr_map["data"], "Données & Variables")
        self.assertEqual(cats_en_map["data"], "Data & Variables")
        self.assertEqual(cats_fr_map["integration"], "Intégrations & Réseau")
        self.assertEqual(cats_en_map["integration"], "Integrations & Network")
        self.assertEqual(cats_fr_map["ai"], "Intelligence Artificielle")
        self.assertEqual(cats_en_map["ai"], "Artificial Intelligence")


    async def test_get_available_nodes_with_lang(self):
        nodes_fr = await ActionRegistryService.get_available_nodes(app=MockApp(), lang="fr")
        nodes_en = await ActionRegistryService.get_available_nodes(app=MockApp(), lang="en")

        node_map_fr = {n["id"]: n for n in nodes_fr}
        node_map_en = {n["id"]: n for n in nodes_en}

        self.assertIn("core.trigger_event", node_map_fr)
        self.assertEqual(node_map_fr["core.trigger_event"]["name"], "Déclencheur d'Événement")
        self.assertEqual(node_map_en["core.trigger_event"]["name"], "Event Trigger")

        self.assertIn("core.if_else", node_map_fr)
        self.assertEqual(node_map_fr["core.if_else"]["name"], "Branchement Si / Sinon (If / Else)")
        self.assertEqual(node_map_en["core.if_else"]["name"], "Branching If / Else")


if __name__ == "__main__":
    unittest.main()







