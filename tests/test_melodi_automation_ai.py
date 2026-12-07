import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from modules.melodi_automation.nodes.base_node import NodeCategory
from modules.melodi_automation.nodes.builtin.ai_nodes import AIChatNode, AIAgentNode
from modules.melodi_automation.nodes.registry import NodeRegistry
from modules.melodi_automation.services.ai_client import AIClient, AIClientError


class DummyApp:
    def __init__(self):
        self.hook_manager = MagicMock()
        self.hook_manager.action = MagicMock()
        self.hook_manager.action._actions = {
            "notification": {
                "send_email": AsyncMock(return_value={"sent": True, "recipient": "test@example.com"})
            },
            "stock": {
                "check": AsyncMock(return_value={"sku": "ITEM-10", "quantity": 42})
            }
        }
        self.hook_manager.action.execute = AsyncMock()
        self.db = MagicMock()


class TestAIClient(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_api_key_and_urls(self):
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gemini-key", "OPENAI_API_KEY": "test-openai-key"}):
            self.assertEqual(AIClient.resolve_api_key("gemini"), "test-gemini-key")
            self.assertEqual(AIClient.resolve_api_key("gemini", explicit_key="custom-key"), "custom-key")
            self.assertEqual(AIClient.resolve_api_key("openai"), "test-openai-key")

            self.assertIn("googleapis.com", AIClient.resolve_base_url("gemini"))
            self.assertIn("api.openai.com", AIClient.resolve_base_url("openai"))
            self.assertEqual(AIClient.resolve_base_url("custom", "http://my-llm:8000/v1"), "http://my-llm:8000/v1")

    async def test_gemini_openai_compatible_call(self):
        fake_response = {
            "id": "chatcmpl-123",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Bonjour ! Je suis Gemini.",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
            "model": "gemini-1.5-flash",
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = fake_response

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp

            res = await AIClient.chat_completion(
                provider="gemini",
                model="gemini-1.5-flash",
                messages=[{"role": "user", "content": "Dis bonjour"}],
                api_key="fake-gemini-key",
            )

            self.assertEqual(res["content"], "Bonjour ! Je suis Gemini.")
            self.assertEqual(res["provider"], "gemini")
            self.assertEqual(res["usage"]["total_tokens"], 18)
            mock_post.assert_called_once()
            call_kwargs = mock_post.call_args[1]
            self.assertIn("Bearer fake-gemini-key", call_kwargs["headers"]["Authorization"])
            self.assertIn("v1beta/openai/chat/completions", mock_post.call_args[0][0])

    async def test_anthropic_call_and_tool_parsing(self):
        fake_anthropic_response = {
            "id": "msg_01",
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Je vais appeler l'outil pour envoyer un email."},
                {
                    "type": "tool_use",
                    "id": "toolu_abc",
                    "name": "action__notification__send_email",
                    "input": {"to": "contact@example.com", "subject": "Test"},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 25, "output_tokens": 30},
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = fake_anthropic_response

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp

            tools = [
                {
                    "type": "function",
                    "function": {
                        "name": "action__notification__send_email",
                        "description": "Send email",
                        "parameters": {"type": "object", "properties": {"to": {"type": "string"}}},
                    },
                }
            ]

            res = await AIClient.chat_completion(
                provider="anthropic",
                model="claude-3-5-sonnet-20241022",
                messages=[
                    {"role": "system", "content": "Système"},
                    {"role": "user", "content": "Envoie un email"},
                ],
                tools=tools,
                api_key="fake-claude-key",
            )

            self.assertIn("Je vais appeler l'outil", res["content"])
            self.assertEqual(len(res["tool_calls"]), 1)
            self.assertEqual(res["tool_calls"][0]["name"], "action__notification__send_email")
            self.assertEqual(res["tool_calls"][0]["arguments"], {"to": "contact@example.com", "subject": "Test"})
            self.assertEqual(res["finish_reason"], "tool_calls")
            self.assertEqual(res["usage"]["total_tokens"], 55)

    async def test_missing_api_key_raises_error(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(AIClientError) as ctx:
                await AIClient.chat_completion(
                    provider="openai",
                    messages=[{"role": "user", "content": "Hello"}],
                    api_key=None,
                )
            self.assertIn("Clé d'API manquante", str(ctx.exception))


class TestAIChatNode(unittest.IsolatedAsyncioTestCase):
    async def test_node_registration_and_category(self):
        NodeRegistry.ensure_initialized()
        node = NodeRegistry.get("core.ai_chat")
        self.assertIsNotNone(node)
        self.assertEqual(node.category, NodeCategory.AI)
        self.assertEqual(node.color, "#06b6d4")

        categories = NodeRegistry.get_categories(lang="fr")
        ai_cat = next((c for c in categories if c["id"] == "ai"), None)
        self.assertIsNotNone(ai_cat)
        self.assertEqual(ai_cat["name"], "Intelligence Artificielle")

    async def test_execute_text_completion(self):
        node = AIChatNode()
        app = DummyApp()
        context = {"payload": {"client_name": "Jean Dupont", "topic": "Relance facture"}}

        mock_completion = {
            "content": "Bonjour Jean Dupont, nous vous relançons pour votre facture.",
            "role": "assistant",
            "model": "gemini-1.5-flash",
            "provider": "gemini",
            "usage": {"prompt_tokens": 12, "completion_tokens": 15, "total_tokens": 27},
        }

        with patch("modules.melodi_automation.services.ai_client.AIClient.chat_completion", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = mock_completion

            result = await node.execute(
                input_data={"order_id": 999},
                config={
                    "provider": "gemini",
                    "model": "gemini-1.5-flash",
                    "prompt": "Rédige un message pour {payload.client_name} au sujet de {payload.topic}",
                    "api_key": "dummy-key",
                    "pass_through_input": True,
                },
                context=context,
                app=app,
            )

            self.assertIn("main", result.active_ports)
            self.assertIn("Bonjour Jean Dupont", result.output_data["content"])
            self.assertEqual(result.output_data["input"], {"order_id": 999})
            self.assertEqual(result.output_data["usage"]["total_tokens"], 27)
            mock_call.assert_called_once()
            call_kwargs = mock_call.call_args[1]
            self.assertIn("Rédige un message pour Jean Dupont", call_kwargs["messages"][1]["content"])

    async def test_execute_json_structured_format(self):
        node = AIChatNode()
        app = DummyApp()
        context = {"payload": {"raw_text": "Facture F-2026-001 de 1500 EUR pour Acme"}}

        mock_completion = {
            "content": '{"invoice_number": "F-2026-001", "amount": 1500, "currency": "EUR", "client": "Acme"}',
            "role": "assistant",
            "model": "gemini-1.5-flash",
            "provider": "gemini",
            "usage": {"total_tokens": 35},
        }

        with patch("modules.melodi_automation.services.ai_client.AIClient.chat_completion", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = mock_completion

            result = await node.execute(
                input_data={},
                config={
                    "provider": "gemini",
                    "prompt": "Extrais les données : {payload.raw_text}",
                    "response_format": "json_object",
                    "api_key": "dummy-key",
                },
                context=context,
                app=app,
            )

            self.assertIn("main", result.active_ports)
            self.assertEqual(result.output_data["json"], {
                "invoice_number": "F-2026-001",
                "amount": 1500,
                "currency": "EUR",
                "client": "Acme",
            })

    async def test_execute_error_routing(self):
        node = AIChatNode()
        app = DummyApp()

        with patch("modules.melodi_automation.services.ai_client.AIClient.chat_completion", new_callable=AsyncMock) as mock_call:
            mock_call.side_effect = AIClientError("Quota dépassé pour Gemini", provider="gemini", status_code=429)

            result = await node.execute(
                input_data={},
                config={
                    "provider": "gemini",
                    "prompt": "Test",
                    "api_key": "dummy-key",
                },
                context={},
                app=app,
            )

            self.assertIn("error", result.active_ports)
            self.assertIn("Quota dépassé", result.output_data["error"])
            self.assertEqual(result.output_data["status_code"], 429)


class TestAIAgentNode(unittest.IsolatedAsyncioTestCase):
    async def test_agent_registration_and_category(self):
        NodeRegistry.ensure_initialized()
        node = NodeRegistry.get("core.ai_agent")
        self.assertIsNotNone(node)
        self.assertEqual(node.category, NodeCategory.AI)
        self.assertEqual(node.color, "#8b5cf6")

    async def test_agent_tool_catalog_building(self):
        app = DummyApp()
        node = AIAgentNode()

        tools_config = [
            "all_actions",
            {"type": "workflow", "workflow_id": "wf-invoice-gen", "name": "generate_invoice", "description": "Génère une facture"},
            {"type": "node", "node_type": "core.set_fields", "name": "custom_set", "description": "Définit des variables"},
        ]

        schemas, dispatch = await node._build_tool_catalog(tools_config, app, {})

        self.assertGreaterEqual(len(schemas), 3)
        self.assertIn("action__notification__send_email", dispatch)
        self.assertEqual(dispatch["action__notification__send_email"]["type"], "action")

        self.assertIn("workflow__generate_invoice", dispatch)
        self.assertEqual(dispatch["workflow__generate_invoice"]["workflow_id"], "wf-invoice-gen")

        self.assertIn("node__custom_set", dispatch)
        self.assertEqual(dispatch["node__custom_set"]["node_id"], "core.set_fields")

    async def test_agent_execution_calling_erp_action(self):
        node = AIAgentNode()
        app = DummyApp()
        app.hook_manager.action.execute.return_value = {"success": True, "email_id": "em_99"}

        turn_1 = {
            "content": "Je vais envoyer l'email de confirmation.",
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "action__notification__send_email",
                    "arguments": {"to": "client@example.com", "subject": "Confirmation"},
                }
            ],
            "finish_reason": "tool_calls",
            "usage": {"total_tokens": 50},
        }

        turn_2 = {
            "content": "L'email de confirmation a été envoyé avec succès au client (ID em_99).",
            "role": "assistant",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": {"total_tokens": 40},
        }

        with patch("modules.melodi_automation.services.ai_client.AIClient.chat_completion", new_callable=AsyncMock) as mock_call:
            mock_call.side_effect = [turn_1, turn_2]

            result = await node.execute(
                input_data={},
                config={
                    "provider": "gemini",
                    "prompt": "Notifie le client par email",
                    "tools": ["action:notification.send_email"],
                    "api_key": "dummy-key",
                },
                context={},
                app=app,
            )

            self.assertIn("main", result.active_ports)
            self.assertIn("email de confirmation a été envoyé", result.output_data["content"])
            self.assertEqual(result.output_data["tool_calls_count"], 1)
            self.assertEqual(result.output_data["iterations"], 2)
            self.assertEqual(result.output_data["usage"]["total_tokens"], 90)

            app.hook_manager.action.execute.assert_called_once_with(
                "notification",
                "send_email",
                {"to": "client@example.com", "subject": "Confirmation"},
            )

    async def test_agent_execution_calling_sub_workflow(self):
        node = AIAgentNode()
        app = DummyApp()

        turn_1 = {
            "content": "Je déclenche le workflow de génération de facture.",
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_wf",
                    "name": "workflow__invoice_generator",
                    "arguments": {"payload": {"client_id": 105, "total": 450}},
                }
            ],
            "finish_reason": "tool_calls",
            "usage": {"total_tokens": 40},
        }

        turn_2 = {
            "content": "La facture #88 a été créée avec succès.",
            "role": "assistant",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": {"total_tokens": 30},
        }

        fake_wf = MagicMock()
        fake_wf.active = True

        with patch("modules.melodi_automation.services.ai_client.AIClient.chat_completion", new_callable=AsyncMock) as mock_ai, \
             patch("modules.melodi_automation.repositories.workflow_repository.WorkflowRepository.get_workflow_by_id", new_callable=AsyncMock) as mock_get_wf, \
             patch("modules.melodi_automation.services.execution_engine.ExecutionEngine.execute", new_callable=AsyncMock) as mock_wf_exec:

            mock_ai.side_effect = [turn_1, turn_2]
            mock_get_wf.return_value = fake_wf
            mock_wf_exec.return_value = {"status": "success", "context": {"last_output": {"invoice_id": 88}}}

            result = await node.execute(
                input_data={},
                config={
                    "provider": "gemini",
                    "prompt": "Génère la facture pour le client 105",
                    "tools": [{"type": "workflow", "workflow_id": "wf-88", "name": "invoice_generator"}],
                    "api_key": "dummy-key",
                },
                context={},
                app=app,
            )

            self.assertIn("main", result.active_ports)
            self.assertIn("La facture #88 a été créée", result.output_data["content"])
            self.assertEqual(result.output_data["tool_calls_count"], 1)
            mock_wf_exec.assert_called_once()

    async def test_agent_execution_calling_another_node(self):
        node = AIAgentNode()
        app = DummyApp()

        turn_1 = {
            "content": "Je définis les variables demandées.",
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_node",
                    "name": "node__var_setter",
                    "arguments": {
                        "fields": [
                            {"key": "calculated_discount", "value": "15%", "type": "string"}
                        ]
                    },
                }
            ],
            "finish_reason": "tool_calls",
            "usage": {"total_tokens": 30},
        }

        turn_2 = {
            "content": "Remise calculée et enregistrée avec succès.",
            "role": "assistant",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": {"total_tokens": 20},
        }

        with patch("modules.melodi_automation.services.ai_client.AIClient.chat_completion", new_callable=AsyncMock) as mock_ai:
            mock_ai.side_effect = [turn_1, turn_2]

            result = await node.execute(
                input_data={},
                config={
                    "provider": "gemini",
                    "prompt": "Calcule et définis la remise",
                    "tools": [{"type": "node", "node_type": "core.set_fields", "name": "var_setter"}],
                    "api_key": "dummy-key",
                },
                context={},
                app=app,
            )

            self.assertIn("main", result.active_ports)
            self.assertIn("Remise calculée", result.output_data["content"])
            self.assertEqual(result.output_data["tool_calls_count"], 1)
            step_results = result.output_data["steps"][0]["tool_results"]
            self.assertEqual(step_results[0]["output"]["calculated_discount"], "15%")

    async def test_agent_anti_recursion_protection(self):
        node = AIAgentNode()
        app = DummyApp()

        turn_1 = {
            "content": "J'appelle le workflow récursif.",
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_loop",
                    "name": "workflow__loop_target",
                    "arguments": {"payload": {}},
                }
            ],
            "finish_reason": "tool_calls",
        }

        turn_2 = {
            "content": "L'appel récursif a été bloqué par sécurité.",
            "role": "assistant",
            "tool_calls": [],
            "finish_reason": "stop",
        }

        with patch("modules.melodi_automation.services.ai_client.AIClient.chat_completion", new_callable=AsyncMock) as mock_ai:
            mock_ai.side_effect = [turn_1, turn_2]

            result = await node.execute(
                input_data={},
                config={
                    "provider": "gemini",
                    "prompt": "Appelle le workflow",
                    "tools": [{"type": "workflow", "workflow_id": "wf-loop-1", "name": "loop_target"}],
                    "api_key": "dummy-key",
                },
                context={"_execution_stack": ["wf-loop-1"]},
                app=app,
            )

            self.assertIn("main", result.active_ports)
            step_results = result.output_data["steps"][0]["tool_results"]
            self.assertIn("Boucle récursive détectée", step_results[0]["output"]["error"])
