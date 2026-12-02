"""Tests for OpenCode Go API provider, GitHub dispatch adapter, API-only agent loop, and generic agent scenarios."""
from __future__ import annotations

import ast
import inspect
import json
import sys
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone

from ai_service.inference import OpenCodeGoAPIProvider
from ai_service.opencode_agent import OpenCodeAPILoop, WorkerConfig, execute_task
from ai_service.providers import GitHubDispatchProvider
from ai_service.runtime import SubmissionRejected
from ai_service.scenarios import compile_task_spec, load_instance, validate_task_spec


@dataclass
class FakeReply:
    status: int
    body: bytes = b''


class RecordingTransport:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def request(self, url, *, headers=None, body=b'', timeout=30, method='POST'):
        self.calls.append({
            'url': url,
            'headers': dict(headers or {}),
            'body': json.loads(body.decode('utf-8')) if body else None,
            'timeout': timeout,
            'method': method,
        })
        return self._responses.pop(0)


class OpenCodeArchitectureTests(unittest.TestCase):
    def test_github_dispatch_provider_validates_url_and_sends_metadata_only(self):
        dispatch_url = (
            'https://api.github.com/repos/example-org/ExampleProject/'
            'actions/workflows/opencode-agent.yml/dispatches'
        )
        transport = RecordingTransport([FakeReply(204)])
        provider = GitHubDispatchProvider(
            dispatch_url, 'synthetic-token', 'https://tasks.example.test/mcp',
            ref='main', transport=transport,
        )
        receipt = provider.submit(
            {'objective': 'secret objective', 'materials': [{'sensitive': 'never-send'}]},
            task_id='task-001',
            owner='example-org/ExampleProject',
        )
        self.assertEqual(receipt['acceptance'], 'workflow_dispatched')
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call['url'], dispatch_url)
        self.assertEqual(call['headers']['Accept'], 'application/vnd.github+json')
        self.assertEqual(call['body'], {
            'ref': 'main',
            'inputs': {
                'task_id': 'task-001',
                'project': 'example-org/ExampleProject',
                'revision': '1',
                'change': 'requested',
                'resource': 'https://tasks.example.test/mcp',
            },
        })

        with self.assertRaises(ValueError):
            GitHubDispatchProvider(
                'https://evil.example/repos/a/b/actions/workflows/x.yml/dispatches',
                'synthetic-token', 'https://tasks.example.test/mcp',
            )
        with self.assertRaises(ValueError):
            GitHubDispatchProvider(
                dispatch_url, 'synthetic-token', 'https://tasks.example.test/mcp', ref='../escape',
            )

    def test_opencode_go_api_provider_executes_structured_output(self):
        schema = {
            'type': 'object',
            'properties': {'verdict': {'type': 'string'}, 'count': {'type': 'integer'}},
            'required': ['verdict', 'count'],
            'additionalProperties': False,
        }
        transport = RecordingTransport([
            FakeReply(200, json.dumps({
                'model': 'deepseek-v4.1-flash',
                'choices': [{'finish_reason': 'stop', 'message': {'content': '{"verdict":"ok","count":3}'}}],
                'usage': {'prompt_tokens': 15, 'completion_tokens': 9, 'total_tokens': 24},
            }).encode('utf-8')),
        ])
        provider = OpenCodeGoAPIProvider(
            lambda: 'synthetic-opencode-key',
            model='opencode-go/deepseek-v4.1-flash',
            api_usage_authorized=True,
            base_url='https://opencode.ai/inference/go/openai/v1/',
            transport=transport,
        )
        reply = provider.submit(
            {
                'model': 'opencode-go/deepseek-v4.1-flash',
                'reasoning_effort': 'medium',
                'objective': 'Count items',
                'materials': [{'items': [1, 2, 3]}],
                'output_schema': schema,
            },
            task_id='task-002',
            owner='example-org/ExampleProject',
        )
        self.assertEqual(reply['status'], 'completed')
        self.assertEqual(reply['output'], {'verdict': 'ok', 'count': 3})
        self.assertEqual(reply['usage'], {'input_tokens': 15, 'output_tokens': 9, 'total_tokens': 24})
        self.assertEqual(transport.calls[0]['url'], 'https://opencode.ai/inference/go/openai/v1/chat/completions')

        with self.assertRaises(ValueError):
            OpenCodeGoAPIProvider(
                lambda: 'synthetic-opencode-key',
                model='opencode-go/deepseek-v4.1-flash',
                api_usage_authorized=False,
            )
        with self.assertRaises(SubmissionRejected):
            provider.submit(
                {'model': 'other-model', 'objective': 'x', 'materials': [], 'output_schema': schema},
                task_id='task-003',
                owner='example-org/ExampleProject',
            )

    def test_headless_agent_loop_handles_429_fallback_and_schema_repair(self):
        schema = {
            'type': 'object',
            'properties': {'summary': {'type': 'string'}, 'score': {'type': 'integer'}},
            'required': ['summary', 'score'],
            'additionalProperties': False,
        }
        task_record = {
            'task_id': 'task-010',
            'status': 'running',
            'revision': 2,
            'cancel_requested': False,
            'request': {
                'model': 'opencode-go/deepseek-v4.1-flash',
                'reasoning_effort': 'high',
                'objective': 'Evaluate synthetic payload',
                'materials': [{'note': 'data only'}],
                'output_schema': schema,
            },
        }
        mcp_transport = RecordingTransport([
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': task_record}}).encode()),
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': {'structuredContent': task_record}}).encode()),
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 3, 'result': {'structuredContent': task_record}}).encode()),
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 4, 'result': {'structuredContent': {'status': 'completed'}}}).encode()),
        ])
        api_transport = RecordingTransport([
            # Primary model hits rolling-window 429 -> switch to fallback model.
            FakeReply(429, b'{"error":"rate_limited"}'),
            # Fallback model first returns schema-invalid JSON -> repair round triggered.
            FakeReply(200, json.dumps({
                'model': 'qwen3-coder',
                'choices': [{'finish_reason': 'stop', 'message': {'content': '{"summary":"missing score"}'}}],
            }).encode()),
            # Repair round returns valid JSON conforming to output_schema.
            FakeReply(200, json.dumps({
                'model': 'qwen3-coder',
                'choices': [{'finish_reason': 'stop', 'message': {'content': '{"summary":"ok","score":5}'}}],
            }).encode()),
        ])
        config = WorkerConfig(
            resource='https://tasks.example.test/mcp',
            project='example-org/ExampleProject',
            task_id='task-010',
            mcp_token='synthetic-mcp-token',
            opencode_api_key='synthetic-opencode-key',
            fallback_models=('opencode-go/qwen3-coder',),
        )
        summary = execute_task(
            config,
            mcp_transport=mcp_transport,
            api_transport=api_transport,
            attempt_id='attempt-fixed-1',
        )
        self.assertEqual(summary, {
            'action': 'completed',
            'task_id': 'task-010',
            'model': 'opencode-go/qwen3-coder',
        })
        self.assertEqual(len(api_transport.calls), 3)
        claim_call = mcp_transport.calls[1]['body']['params']
        self.assertEqual(claim_call['name'], 'claim_task')
        self.assertEqual(set(claim_call['arguments']), {'project', 'task_id', 'attempt_id'})
        report_call = mcp_transport.calls[-1]['body']['params']
        self.assertEqual(report_call['name'], 'report_task_result')
        self.assertEqual(set(report_call['arguments']), {'project', 'task_id', 'attempt_id', 'revision', 'status', 'output'})
        self.assertEqual(report_call['arguments']['status'], 'completed')
        self.assertEqual(report_call['arguments']['output'], {'summary': 'ok', 'score': 5})
        self.assertEqual(report_call['arguments']['attempt_id'], 'attempt-fixed-1')

    def test_headless_agent_loop_handles_followups_cancellation_and_model_mismatch(self):
        import os
        from unittest.mock import patch
        from ai_service.opencode_agent import DEFAULT_OPENCODE_GO_BASE_URL, _config_from_env

        with patch.dict(os.environ, {
            'AI_SERVICE_TASK_RESOURCE': 'https://tasks.example.test/mcp',
            'AI_SERVICE_TASK_PROJECT': 'example-org/ExampleProject',
            'AI_SERVICE_TASK_ID': 'task-env-1',
            'AI_SERVICE_MCP_TOKEN': 'mcp-tok',
            'AI_SERVICE_OPENCODE_GO_API_KEY': 'oc-key',
            'AI_SERVICE_OPENCODE_BASE_URL': '',
            'AI_SERVICE_ATTEMPT_ID': 'opencode-run-42',
        }, clear=False):
            cfg = _config_from_env()
        self.assertEqual(cfg.base_url, DEFAULT_OPENCODE_GO_BASE_URL)
        self.assertEqual(cfg.attempt_id, 'opencode-run-42')

        schema = {
            'type': 'object',
            'properties': {'summary': {'type': 'string'}},
            'required': ['summary'],
            'additionalProperties': False,
        }
        claimed_rev1 = {
            'task_id': 'task-011',
            'status': 'running',
            'revision': 1,
            'request': {'model': 'opencode-go/glm-5.3', 'objective': 'Analyze', 'materials': [], 'output_schema': schema},
            'messages': [],
        }
        updated_rev2 = {
            'task_id': 'task-011',
            'status': 'running',
            'revision': 2,
            'request': {'model': 'opencode-go/glm-5.3', 'objective': 'Analyze', 'materials': [], 'output_schema': schema},
            'messages': [{'text': 'new evidence'}],
        }
        mcp_transport = RecordingTransport([
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': claimed_rev1}}).encode()),
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': {'structuredContent': claimed_rev1}}).encode()),
            # First get_task after inference sees revision bumped to 2 -> rerun with follow-up messages.
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 3, 'result': {'structuredContent': updated_rev2}}).encode()),
            # Second get_task sees status == 'cancel_requested' (Python runtime style).
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 4, 'result': {'structuredContent': {**updated_rev2, 'status': 'cancel_requested'}}}).encode()),
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 5, 'result': {'structuredContent': {'status': 'cancelled'}}}).encode()),
        ])
        api_transport = RecordingTransport([
            # Wrong model first -> rejected; second matches glm-5.3.
            FakeReply(200, json.dumps({'model': 'unexpected-model', 'choices': [{'finish_reason': 'stop', 'message': {'content': '{"summary":"bad"}'}}]}).encode()),
            FakeReply(200, json.dumps({'model': 'glm-5.3', 'choices': [{'finish_reason': 'stop', 'message': {'content': '{"summary":"rev1"}'}}]}).encode()),
            FakeReply(200, json.dumps({'model': 'glm-5.3', 'choices': [{'finish_reason': 'stop', 'message': {'content': '{"summary":"rev2"}'}}]}).encode()),
        ])
        summary = execute_task(WorkerConfig(
            resource='https://tasks.example.test/mcp',
            project='example-org/ExampleProject',
            task_id='task-011',
            mcp_token='synthetic-mcp-token',
            opencode_api_key='synthetic-opencode-key',
            attempt_id='opencode-run-42',
        ), mcp_transport=mcp_transport, api_transport=api_transport)
        self.assertEqual(summary, {'action': 'cancelled', 'task_id': 'task-011'})
        # Verify follow-up message was included on the rev2 inference call.
        rev2_payload = api_transport.calls[-1]['body']['messages'][1]['content']
        self.assertTrue(any('new evidence' in part.get('text', '') for part in rev2_payload))
        cancel_report = mcp_transport.calls[-1]['body']['params']
        self.assertEqual(cancel_report['arguments'], {
            'project': 'example-org/ExampleProject',
            'task_id': 'task-011',
            'attempt_id': 'opencode-run-42',
            'revision': 2,
            'status': 'cancelled',
        })

    def test_scenario_contract_accepts_vendor_neutral_agent_worker_type(self):
        instance = load_instance({
            'schema_version': 'scenario.instance.v1',
            'id': 'generic-agent-investigation',
            'project': 'example-org/example-repo',
            'template': 'investigation',
            'template_version': '1',
            'enabled': True,
            'config_revision': '0' * 40,
            'approvals': {'activation_ref': 'approval:act-1'},
            'inputs': {
                'manifest_ref': 'manifest:inv-1',
                'data_classification': 'synthetic',
                'fields': {
                    'symptoms_ref': 'symptoms:v1',
                    'code_revision': 'a' * 40,
                    'read_allowlist_ref': 'allowlist:v1',
                    'checklist_ref': 'checklist:v1',
                },
            },
            'stages': [{
                'phase': 'analyze',
                'role': 'analyst',
                'worker_type': 'agent',
                'route_ref': 'route:opencode-default',
                'model_ref': 'model:opencode-default',
            }],
            'executor_ref': None,
            'output': {
                'schema_ref': 'schema:investigation.v1',
                'evidence_store_ref': 'store:v1',
                'public_projection_ref': 'proj:v1',
                'retention_policy_ref': 'retain:v1',
                'sink_ref': 'sink:v1',
            },
        })
        task = compile_task_spec(
            instance,
            occurrence='2026-12-03T00:00:00Z',
            phase='analyze',
            role='analyst',
            input_manifest_sha256='1' * 64,
            submitted_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
        )
        self.assertEqual(task['worker_type'], 'agent')
        validate_task_spec(task, instance=instance)

    def test_non_429_error_raises_immediately_without_trying_fallbacks(self):
        schema = {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok'], 'additionalProperties': False}
        api_transport = RecordingTransport([FakeReply(401, b'{"error":"unauthorized"}')])
        loop = OpenCodeAPILoop('synthetic-key', transport=api_transport)
        with self.assertRaisesRegex(RuntimeError, 'HTTP 401'):
            loop.run(
                {'model': 'glm-5.3', 'objective': 'Check', 'materials': [], 'output_schema': schema},
                fallback_models=('qwen4-max', 'kimi-k3.1-pro'),
            )
        self.assertEqual(len(api_transport.calls), 1)

    def test_unexpected_exception_reports_failed_after_claim(self):
        claimed = {
            'task_id': 'task-012',
            'status': 'running',
            'revision': 1,
            'request': {'model': 'glm-5.3', 'objective': 'Check', 'materials': []},  # missing output_schema -> KeyError
        }
        mcp_transport = RecordingTransport([
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': claimed}}).encode()),
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': {'structuredContent': claimed}}).encode()),
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 3, 'result': {'structuredContent': claimed}}).encode()),
            FakeReply(200, json.dumps({'jsonrpc': '2.0', 'id': 4, 'result': {'structuredContent': {'status': 'failed'}}}).encode()),
        ])
        summary = execute_task(WorkerConfig(
            resource='https://tasks.example.test/mcp',
            project='example-org/ExampleProject',
            task_id='task-012',
            mcp_token='synthetic-mcp-token',
            opencode_api_key='synthetic-opencode-key',
            attempt_id='opencode-run-43',
        ), mcp_transport=mcp_transport, api_transport=RecordingTransport([]))
        self.assertEqual(summary['action'], 'failed')
        self.assertEqual(mcp_transport.calls[-1]['body']['params']['arguments']['status'], 'failed')

    def test_headless_agent_imports_no_shell_or_subprocess_modules(self):
        mod = sys.modules['ai_service.opencode_agent']
        tree = ast.parse(inspect.getsource(mod))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split('.')[0])
        self.assertTrue(imported.isdisjoint({'subprocess', 'pty', 'shutil'}))

    def test_sync_async_aliases_and_opencode_provider_readiness(self):
        from ai_service.routing import normalize_mode, provider_readiness, resolve_scenario_mode
        self.assertEqual(normalize_mode('sync'), 'api')
        self.assertEqual(normalize_mode('async'), 'agent')
        self.assertEqual(resolve_scenario_mode({'mode': 'sync', 'providers': ['opencode-go']}, 'simple'), 'api')
        self.assertEqual(resolve_scenario_mode({'mode': 'async', 'providers': ['opencode']}, 'complex'), 'agent')
        ready_api = provider_readiness('opencode-go', configured_providers={
            'opencode-go': {'type': 'opencode_go', 'enabled': True, 'api_usage_authorized': True, 'key_env': 'K'},
        }, env={'K': 'synthetic'}, has_dot_subscription=False)
        self.assertEqual(ready_api, (True, 'ready'))
        ready_agent = provider_readiness('opencode', configured_providers={
            'opencode': {
                'type': 'github_dispatch',
                'enabled': True,
                'url': 'https://api.github.com/repos/example-org/ExampleProject/actions/workflows/opencode-agent.yml/dispatches',
                'key_env': 'T',
            },
        }, env={'T': 'synthetic'}, has_dot_subscription=False)
        self.assertEqual(ready_agent, (True, 'ready'))


if __name__ == '__main__':
    unittest.main()
