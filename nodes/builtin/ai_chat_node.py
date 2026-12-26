"""Nœud d'automatisation ``AIChatNode`` (complétion LLM simple)."""

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional

from ..base_node import BaseNode, NodeCategory, NodeExecutionResult, NodePort
from ...services.ai_client import AIClient, AIClientError

logger = logging.getLogger("melodi.automation.nodes.ai")


class AIChatNode(BaseNode):
    """
    Nœud de complétion et de génération IA (LLM).
    Permet d'envoyer des prompts avec contexte dynamique vers Gemini, OpenAI, Claude, Mistral, Ollama, etc.
    Supporte les formats texte brut et JSON structuré.
    """

    id = "core.ai_chat"
    name = "Chat IA"
    name_t = "nodes.ai_chat.name"
    category = NodeCategory.AI
    icon = "chat"
    color = "#06b6d4"
    description = "Génère du texte, des analyses, des résumés ou du JSON structuré via un modèle d'IA (Gemini, OpenAI, Claude, etc.)."
    description_t = "nodes.ai_chat.description"

    def __init__(self):
        self.inputs = [
            NodePort(id="main", label="Entrée", label_t="ports.input", port_type="main")
        ]
        self.outputs = [
            NodePort(
                id="main",
                label="Réponse IA",
                label_t="nodes.ai_chat.ports.success",
                port_type="main",
                color="#06b6d4",
                description="Réponse générée par le modèle d'IA",
                description_t="nodes.ai_chat.ports.success_desc",
            ),
            NodePort(
                id="error",
                label="Erreur IA",
                label_t="nodes.ai_chat.ports.error",
                port_type="error",
                color="#ef4444",
                description="Emprunté en cas d'erreur de quota, clé invalide ou indisponibilité",
                description_t="nodes.ai_chat.ports.error_desc",
            ),
        ]
        super().__init__()

    def get_schema(self) -> Dict[str, Any]:
        return {
            "provider": {
                "type": "select",
                "label": "Fournisseur d'IA",
                "label_t": "nodes.ai_chat.fields.provider.label",
                "options": [
                    {"label": "Google Gemini (Recommandé)", "label_t": "nodes.ai_chat.fields.provider.gemini", "value": "gemini"},
                    {"label": "OpenAI (GPT-4o, GPT-4o-mini)", "label_t": "nodes.ai_chat.fields.provider.openai", "value": "openai"},
                    {"label": "Anthropic Claude (3.5 Sonnet, 3 Haiku)", "label_t": "nodes.ai_chat.fields.provider.anthropic", "value": "anthropic"},
                    {"label": "Mistral AI", "label_t": "nodes.ai_chat.fields.provider.mistral", "value": "mistral"},
                    {"label": "Ollama (Modèles Locaux Open-Source)", "label_t": "nodes.ai_chat.fields.provider.ollama", "value": "ollama"},
                    {"label": "Endpoint Personnalisé (Compatible OpenAI)", "label_t": "nodes.ai_chat.fields.provider.custom", "value": "custom"},
                ],
                "default": "gemini",
                "required": True,
            },
            "model": {
                "type": "string",
                "label": "Modèle",
                "label_t": "nodes.ai_chat.fields.model.label",
                "default": "gemini-1.5-flash",
                "description": "Nom du modèle (ex: gemini-1.5-flash, gpt-4o-mini, claude-3-5-sonnet-20241022, mistral-small-latest, llama3.2).",
                "description_t": "nodes.ai_chat.fields.model.description",
            },
            "api_key": {
                "type": "string",
                "label": "Clé d'API",
                "label_t": "nodes.ai_chat.fields.api_key.label",
                "description": "Laissez vide pour utiliser la variable d'environnement (ex: GEMINI_API_KEY, OPENAI_API_KEY). Supporte {env.KEY}.",
                "description_t": "nodes.ai_chat.fields.api_key.description",
            },
            "base_url": {
                "type": "string",
                "label": "URL de base (Optionnel)",
                "label_t": "nodes.ai_chat.fields.base_url.label",
                "description": "Utile pour Ollama (ex: http://localhost:11434/v1) ou passerelles IA d'entreprise.",
                "description_t": "nodes.ai_chat.fields.base_url.description",
            },
            "system_prompt": {
                "type": "string",
                "label": "Message Système (Instructions)",
                "label_t": "nodes.ai_chat.fields.system_prompt.label",
                "default": "Tu es un assistant IA précis, courtois et expert.",
                "description": "Définit le rôle et les contraintes du modèle. Supporte les variables {payload.foo}.",
                "description_t": "nodes.ai_chat.fields.system_prompt.description",
            },
            "prompt": {
                "type": "string",
                "label": "Prompt Utilisateur (Question / Requête)",
                "label_t": "nodes.ai_chat.fields.prompt.label",
                "required": True,
                "description": "Contenu envoyé au modèle. Supporte {payload.texte}, {steps.http_1.data}, etc.",
                "description_t": "nodes.ai_chat.fields.prompt.description",
            },
            "response_format": {
                "type": "select",
                "label": "Format de la réponse",
                "label_t": "nodes.ai_chat.fields.response_format.label",
                "options": [
                    {"label": "Texte brut (Standard)", "label_t": "nodes.ai_chat.fields.response_format.text", "value": "text"},
                    {"label": "JSON structuré (json_object)", "label_t": "nodes.ai_chat.fields.response_format.json_object", "value": "json_object"},
                ],
                "default": "text",
            },
            "temperature": {
                "type": "number",
                "label": "Température (Créativité)",
                "label_t": "nodes.ai_chat.fields.temperature.label",
                "default": 0.7,
                "description": "Entre 0.0 (déterministe et précis) et 1.0 (créatif).",
                "description_t": "nodes.ai_chat.fields.temperature.description",
            },
            "max_tokens": {
                "type": "number",
                "label": "Jetons Maximum (Max Tokens)",
                "label_t": "nodes.ai_chat.fields.max_tokens.label",
                "default": 2048,
            },
            "pass_through_input": {
                "type": "boolean",
                "label": "Relayer les données d'entrée reçues",
                "label_t": "nodes.ai_chat.fields.pass_through_input.label",
                "default": False,
            },
        }

    async def execute(
        self,
        input_data: Any,
        config: Dict[str, Any],
        context: Dict[str, Any],
        app: Any,
    ) -> NodeExecutionResult:
        from ...services.execution_engine import ExecutionEngine

        eval_context = dict(context)
        eval_context["context"] = context
        if isinstance(input_data, dict):
            eval_context.setdefault("input", input_data)
            for k, v in input_data.items():
                if k not in eval_context:
                    eval_context[k] = v

        provider = str(config.get("provider") or "gemini").lower()
        model = ExecutionEngine.interpolate_value(config.get("model") or "", eval_context) or None
        api_key_raw = config.get("api_key") or ""
        api_key = str(ExecutionEngine.interpolate_value(api_key_raw, eval_context)).strip() or None
        base_url_raw = config.get("base_url") or ""
        base_url = str(ExecutionEngine.interpolate_value(base_url_raw, eval_context)).strip() or None

        raw_system = config.get("system_prompt") or "Tu es un assistant IA précis, courtois et expert."
        system_prompt = str(ExecutionEngine.interpolate_value(raw_system, eval_context))

        raw_prompt = config.get("prompt") or ""
        prompt = str(ExecutionEngine.interpolate_value(raw_prompt, eval_context))

        if not prompt:
            return NodeExecutionResult(
                output_data={"error": "Le champ 'prompt' est obligatoire.", "provider": provider},
                active_ports=["error"],
            )

        temperature = float(config.get("temperature") if config.get("temperature") is not None else 0.7)
        max_tokens = int(config.get("max_tokens") or 2048)
        response_format = config.get("response_format") or "text"

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ]

        try:
            res = await AIClient.chat_completion(
                provider=provider,
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
                api_key=api_key,
                base_url=base_url,
            )
        except AIClientError as e:
            logger.warning("Erreur AIClient (%s): %s", provider, e.message)
            return NodeExecutionResult(
                output_data=e.to_dict(),
                active_ports=["error"],
            )
        except Exception as e:
            logger.exception("Erreur inattendue dans AIChatNode (%s)", provider)
            return NodeExecutionResult(
                output_data={"error": str(e), "provider": provider},
                active_ports=["error"],
            )

        output_data: Dict[str, Any] = {
            "content": res.get("content", ""),
            "role": res.get("role", "assistant"),
            "model": res.get("model"),
            "provider": res.get("provider"),
            "usage": res.get("usage", {}),
        }

        # Si le mode json_object est demandé, tenter de parser le JSON
        if response_format == "json_object" and output_data["content"]:
            try:
                output_data["json"] = json.loads(output_data["content"])
            except Exception:
                # Recherche d'un bloc ```json ... ```
                m = re.search(r"```json\s*(\{.*?\})\s*```", output_data["content"], re.DOTALL)
                if m:
                    try:
                        output_data["json"] = json.loads(m.group(1))
                    except Exception:
                        output_data["json"] = None
                else:
                    output_data["json"] = None

        if config.get("pass_through_input") and isinstance(input_data, dict):
            output_data["input"] = input_data

        return NodeExecutionResult(output_data=output_data, active_ports=["main"])

