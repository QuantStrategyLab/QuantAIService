from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from ai_service.gemini import GeminiProvider
from ai_service.health import (
    MAX_COOLDOWN_SECONDS,
    classify_rejection_cooldown,
    initialize_provider_health,
    parse_retry_after_seconds,
    record_provider_failure,
)
from ai_service.inference import OpenCodeGoAPIProvider
from ai_service.providers import ClaudeRoutineProvider, WebhookTriggerProvider
from ai_service.routing import decide_route, provider_readiness
from ai_service.runtime import Policy, TaskRuntime
from ai_service.transport import HttpReply

ROUTING = {
    'schema_version': 'task.routing.v1',
    'categories': {'ops': {'default_complexity': 'simple'}},
    'scenarios': {
        'api_failover': {
            'category': 'ops',
            'mode': 'api',
            'providers': ['opencode_api', 'gemini'],
            'matching': {'default_complexity': 'simple'},
        },
        'agent_failover': {
            'category': 'ops',
            'mode': 'agent',
            'providers': ['clauderoutine', 'backup_hook'],
            'matching': {'default_complexity': 'simple'},
        },
    },
    'complexity_tiers': {
        'simple': {
            'opencode_api': {'model': 'glm-5.3', 'reasoning_effort': 'low'},
            'gemini': {'model': 'gemini-2.5-flash', 'reasoning_effort': 'low'},
            'clauderoutine': {'model': 'claude-routine-model', 'reasoning_effort': 'low'},
            'backup_hook': {'model': 'backup-agent-model', 'reasoning_effort': 'low'},
        },
        'standard': {
            'opencode_api': {'model': 'glm-5.3', 'reasoning_effort': 'medium'},
            'gemini': {'model': 'gemini-2.5-flash', 'reasoning_effort': 'medium'},
            'clauderoutine': {'model': 'claude-routine-model', 'reasoning_effort': 'medium'},
            'backup_hook': {'model': 'backup-agent-model', 'reasoning_effort': 'medium'},
        },
        'complex': {
            'opencode_api': {'model': 'glm-5.3', 'reasoning_effort': 'high'},
            'gemini': {'model': 'gemini-2.5-flash', 'reasoning_effort': 'high'},
            'clauderoutine': {'model': 'claude-routine-model', 'reasoning_effort': 'high'},
            'backup_hook': {'model': 'backup-agent-model', 'reasoning_effort': 'high'},
        },
    },
}


class _StubTransport:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[str] = []

    def request(self, url, *, method='POST', headers=None, body=b'', timeout=None):
        del method, headers, body, timeout
        self.calls.append(url)
        return self._handler(url)


class ProviderFailoverTests(unittest.TestCase):
    def test_cooldown_classification_and_retry_after(self):
        self.assertEqual(classify_rejection_cooldown(402), 'billing_exhausted')
        self.assertEqual(classify_rejection_cooldown(429), 'rate_limited')
        self.assertEqual(classify_rejection_cooldown(401), 'auth_rejected')
        self.assertEqual(classify_rejection_cooldown(403), 'auth_rejected')
        self.assertIsNone(classify_rejection_cooldown(400))
        self.assertIsNone(classify_rejection_cooldown(422))

        self.assertEqual(parse_retry_after_seconds({'Retry-After': '90'}), 90)
        self.assertEqual(parse_retry_after_seconds({'retry-after': '999999'}), 21600)
        self.assertIsNone(parse_retry_after_seconds({'Retry-After': '0'}))

    def test_decide_route_skips_cooled_down_and_half_open_probes_earliest_expiry(self):
        configured = {
            'opencode_api': {'type': 'opencode_go', 'enabled': True, 'api_usage_authorized': True, 'key_env': 'OC_KEY'},
            'gemini': {'type': 'gemini_api', 'enabled': True, 'api_usage_authorized': True, 'key_env': 'GEM_KEY'},
        }
        env = {'OC_KEY': 'oc-secret', 'GEM_KEY': 'gem-secret'}
        health_one_down = {
            'opencode_api': {'cooling_down': True, 'reason': 'billing_exhausted', 'cooldown_until': 2000.0},
            'gemini': {'cooling_down': False, 'reason': None, 'cooldown_until': 0.0},
        }
        decision1 = decide_route(
            ROUTING,
            {'scenario': 'api_failover', 'objective': 'ping', 'materials': [], 'output_schema': {'type': 'object'}},
            project='ExampleOrg/ExampleRepo',
            provider_ready=lambda name: provider_readiness(
                name, env=env, configured_providers=configured, has_dot_subscription=False, health=health_one_down[name],
            ),
            provider_health=lambda name: health_one_down[name],
        )
        self.assertEqual(decision1.provider, 'gemini')
        self.assertIn('skip:opencode_api:cooldown:billing_exhausted', decision1.reason)
        self.assertEqual(
            decision1.fallbacks,
            ({'provider': 'opencode_api', 'model': 'glm-5.3', 'reasoning_effort': 'low'},),
        )

        health_all_down = {
            'opencode_api': {'cooling_down': True, 'reason': 'billing_exhausted', 'cooldown_until': 5000.0},
            'gemini': {'cooling_down': True, 'reason': 'rate_limited', 'cooldown_until': 1500.0},
        }
        decision2 = decide_route(
            ROUTING,
            {'scenario': 'api_failover', 'objective': 'ping', 'materials': [], 'output_schema': {'type': 'object'}},
            project='ExampleOrg/ExampleRepo',
            provider_ready=lambda name: provider_readiness(
                name, env=env, configured_providers=configured, has_dot_subscription=False, health=health_all_down[name],
            ),
            provider_health=lambda name: health_all_down[name],
        )
        self.assertEqual(decision2.provider, 'gemini')
        self.assertIn('half_open:gemini', decision2.reason)

    def test_runtime_api_failover_on_402_cooldown_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = {'opencode': '402'}

            def handle_opencode(_url):
                if state['opencode'] == '402':
                    return HttpReply(402, b'{"error":"insufficient_balance"}')
                if state['opencode'] == '400':
                    return HttpReply(400, b'{"error":"bad_request"}')
                if state['opencode'] == '503':
                    return HttpReply(503, b'unavailable')
                payload = {
                    'model': 'opencode-go/glm-5.3',
                    'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'ok': True, 'source': 'opencode'})}}],
                    'usage': {'prompt_tokens': 5, 'completion_tokens': 3, 'total_tokens': 8},
                }
                return HttpReply(200, json.dumps(payload).encode())

            def handle_gemini(_url):
                payload = {
                    'modelVersion': 'gemini-2.5-flash',
                    'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps({'ok': True, 'source': 'gemini'})}]}}],
                    'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 3, 'totalTokenCount': 8},
                }
                return HttpReply(200, json.dumps(payload).encode())

            oc_transport = _StubTransport(handle_opencode)
            gem_transport = _StubTransport(handle_gemini)
            providers = {
                'opencode_api': OpenCodeGoAPIProvider(
                    lambda: 'oc-key', model='glm-5.3', api_usage_authorized=True, transport=oc_transport,
                ),
                'gemini': GeminiProvider(
                    lambda: 'gem-key', model='gemini-2.5-flash', api_usage_authorized=True, transport=gem_transport,
                ),
            }
            policy = Policy(
                providers={'api': 'opencode_api', 'api:gemini': 'gemini'},
                models={'opencode_api': {'glm-5.3'}, 'gemini': {'gemini-2.5-flash'}},
                routing=ROUTING,
            )
            runtime = TaskRuntime(
                Path(tmp) / 'state.db',
                providers,
                {'ExampleOrg/Repo': policy},
                provider_ready=lambda name, _owner: (name in providers, 'ready'),
            )

            req = {
                'scenario': 'api_failover',
                'objective': 'summarize',
                'materials': [],
                'output_schema': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}, 'source': {'type': 'string'}}, 'required': ['ok', 'source']},
            }
            t1 = runtime.submit('ExampleOrg/Repo', 'k1', req)
            self.assertEqual(t1['provider'], 'opencode_api')
            self.assertNotIn('fallbacks', t1)

            # First tick fails over from opencode_api (402) to gemini synchronously; second tick polls completion.
            runtime.tick()
            runtime.tick()
            done1 = runtime.get('ExampleOrg/Repo', t1['id'])
            self.assertEqual(done1['status'], 'completed')
            self.assertEqual(done1['provider'], 'gemini')
            self.assertEqual(done1['output'], {'ok': True, 'source': 'gemini'})

            oc_health = runtime.provider_health_for('opencode_api')
            self.assertTrue(oc_health['cooling_down'])
            self.assertEqual(oc_health['reason'], 'billing_exhausted')
            self.assertEqual(oc_health['http_status'], 402)

            # Next submission skips cooled-down opencode_api directly without calling it.
            oc_calls_before = len(oc_transport.calls)
            t2 = runtime.submit('ExampleOrg/Repo', 'k2', req)
            self.assertEqual(t2['provider'], 'gemini')
            runtime.tick()
            runtime.tick()
            self.assertEqual(len(oc_transport.calls), oc_calls_before)
            self.assertEqual(runtime.get('ExampleOrg/Repo', t2['id'])['status'], 'completed')

            # Expire cooldown and verify opencode_api automatically resumes and clears cooldown.
            state['opencode'] = 'ok'
            with runtime.connection() as db:
                db.execute('UPDATE provider_health SET cooldown_until=? WHERE provider=?', (time.time() - 1, 'opencode_api'))
            t3 = runtime.submit('ExampleOrg/Repo', 'k3', req)
            self.assertEqual(t3['provider'], 'opencode_api')
            runtime.tick()
            runtime.tick()
            done3 = runtime.get('ExampleOrg/Repo', t3['id'])
            self.assertEqual(done3['status'], 'completed')
            self.assertEqual(done3['provider'], 'opencode_api')
            self.assertEqual(done3['output'], {'ok': True, 'source': 'opencode'})
            self.assertFalse(runtime.provider_health_for('opencode_api')['cooling_down'])

            # Request-level 400 does not trigger failover or poison cooldown; 503 stays outcome_unknown.
            state['opencode'] = '400'
            t400 = runtime.submit('ExampleOrg/Repo', 'k400', req)
            runtime.tick()
            done400 = runtime.get('ExampleOrg/Repo', t400['id'])
            self.assertEqual(done400['status'], 'failed')
            self.assertEqual(done400['error'], 'submission_rejected')
            self.assertFalse(runtime.provider_health_for('opencode_api')['cooling_down'])

            state['opencode'] = '503'
            t503 = runtime.submit('ExampleOrg/Repo', 'k503', req)
            runtime.tick()
            done503 = runtime.get('ExampleOrg/Repo', t503['id'])
            self.assertEqual(done503['status'], 'outcome_unknown')
            self.assertEqual(done503['error'], 'acceptance_unknown')

    def test_runtime_subscription_agent_failover_on_403_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            routine_transport = _StubTransport(lambda _url: HttpReply(403, b'expired'))
            backup_transport = _StubTransport(lambda _url: HttpReply(200, b'{"ok":true}'))
            providers = {
                'clauderoutine': ClaudeRoutineProvider(
                    'https://api.anthropic.com/v1/claude_code/routines/trig_SYNTHETIC01/fire',
                    'routine-key',
                    'https://tasks.example.test/mcp',
                    transport=routine_transport,
                ),
                'backup_hook': WebhookTriggerProvider(
                    'https://agent.example.test/hook',
                    'backup-key',
                    'https://tasks.example.test/mcp',
                    transport=backup_transport,
                ),
            }
            policy = Policy(
                providers={'agent': 'clauderoutine', 'agent:backup': 'backup_hook'},
                models={'clauderoutine': {'claude-routine-model'}, 'backup_hook': {'backup-agent-model'}},
                routing=ROUTING,
            )
            runtime = TaskRuntime(
                Path(tmp) / 'agent.db',
                providers,
                {'ExampleOrg/Repo': policy},
                provider_ready=lambda name, _owner: (name in providers, 'ready'),
            )
            req = {
                'scenario': 'agent_failover',
                'objective': 'deep review',
                'materials': [],
                'output_schema': {'type': 'object'},
            }
            t1 = runtime.submit('ExampleOrg/Repo', 'a1', req)
            self.assertEqual(t1['provider'], 'clauderoutine')
            runtime.tick()
            after1 = runtime.get('ExampleOrg/Repo', t1['id'])
            self.assertEqual(after1['provider'], 'backup_hook')
            self.assertEqual(after1['status'], 'running')
            self.assertTrue(runtime.provider_health_for('clauderoutine')['cooling_down'])

            routine_calls = len(routine_transport.calls)
            t2 = runtime.submit('ExampleOrg/Repo', 'a2', req)
            self.assertEqual(t2['provider'], 'backup_hook')
            runtime.tick()
            self.assertEqual(len(routine_transport.calls), routine_calls)

    def test_cooldown_backoff_caps_nonfinite_override_and_retry_after_propagation(self):
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        initialize_provider_health(db)

        # Non-finite / overflow PROVIDER_COOLDOWN_SECONDS must never raise OverflowError.
        for bad in ('inf', 'Infinity', '1e999', 'nan', '-5', 'abc'):
            h = record_provider_failure(
                db, f'bad_{bad}', reason='rate_limited', http_status=429, now=1000.0,
                env={'PROVIDER_COOLDOWN_SECONDS': bad},
            )
            self.assertEqual(h['cooldown_until'], 1900.0)

        # Bounded exponential backoff: 1x -> 2x -> 4x -> 4x (capped at MAX_COOLDOWN_SECONDS).
        h1 = record_provider_failure(db, 'exp', reason='rate_limited', http_status=429, now=1000.0, env={'PROVIDER_COOLDOWN_SECONDS': '100'})
        h2 = record_provider_failure(db, 'exp', reason='rate_limited', http_status=429, now=1000.0, env={'PROVIDER_COOLDOWN_SECONDS': '100'})
        h3 = record_provider_failure(db, 'exp', reason='rate_limited', http_status=429, now=1000.0, env={'PROVIDER_COOLDOWN_SECONDS': '100'})
        h4 = record_provider_failure(db, 'exp', reason='rate_limited', http_status=429, now=1000.0, env={'PROVIDER_COOLDOWN_SECONDS': '100'})
        self.assertEqual([h1['cooldown_until'], h2['cooldown_until'], h3['cooldown_until'], h4['cooldown_until']],
                         [1100.0, 1200.0, 1400.0, 1400.0])

        h_cap = record_provider_failure(db, 'capped', reason='billing_exhausted', http_status=402, now=1000.0,
                                        env={'PROVIDER_COOLDOWN_SECONDS': '999999'})
        self.assertEqual(h_cap['cooldown_until'], 1000.0 + MAX_COOLDOWN_SECONDS)

        # Retry-After takes precedence over env override.
        h_ra = record_provider_failure(db, 'ra', reason='rate_limited', http_status=429, retry_after_seconds=45, now=1000.0,
                                       env={'PROVIDER_COOLDOWN_SECONDS': '500'})
        self.assertEqual(h_ra['cooldown_until'], 1045.0)
        db.close()

        # End-to-end 429 + Retry-After header propagates into provider_health and cleans task_fallbacks on completion.
        with tempfile.TemporaryDirectory() as tmp:
            oc_transport = _StubTransport(lambda _url: HttpReply(429, b'rate limit', headers={'retry-after': '120'}))
            gem_payload = {
                'modelVersion': 'gemini-2.5-flash',
                'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps({'ok': True})}]}}],
            }
            gem_transport = _StubTransport(lambda _url: HttpReply(200, json.dumps(gem_payload).encode()))
            providers = {
                'opencode_api': OpenCodeGoAPIProvider(lambda: 'oc-key', model='glm-5.3', api_usage_authorized=True, transport=oc_transport),
                'gemini': GeminiProvider(
                    lambda: 'gem-key',
                    model='gemini-2.5-flash',
                    api_usage_authorized=True,
                    transport=gem_transport,
                    tier_models={'simple': ['gemini-2.5-flash', 'gemini-2.5-flash-lite']},
                ),
            }
            policy = Policy(
                providers={'api': 'opencode_api', 'api:gemini': 'gemini'},
                models={'opencode_api': {'glm-5.3'}, 'gemini': {'gemini-2.5-flash'}},
                routing=ROUTING,
            )
            runtime = TaskRuntime(
                Path(tmp) / 'ra.db', providers, {'ExampleOrg/Repo': policy},
                provider_ready=lambda name, _owner: (name in providers, 'ready'),
            )
            req = {
                'scenario': 'api_failover',
                'objective': 'retry-after check',
                'materials': [],
                'output_schema': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok']},
            }
            before = time.time()
            t = runtime.submit('ExampleOrg/Repo', 'ra-1', req)
            runtime.tick()
            runtime.tick()
            done = runtime.get('ExampleOrg/Repo', t['id'])
            self.assertEqual(done['status'], 'completed')
            self.assertEqual(done['provider'], 'gemini')
            oc_health = runtime.provider_health_for('opencode_api')
            self.assertEqual(oc_health['reason'], 'rate_limited')
            self.assertEqual(oc_health['http_status'], 429)
            self.assertGreaterEqual(oc_health['cooldown_until'], before + 115)
            self.assertLessEqual(oc_health['cooldown_until'], time.time() + 125)
            with runtime.connection() as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM task_fallbacks').fetchone()[0], 0)

    def test_runtime_api_handoff_uses_select_api_model_and_rejects_non_ascii_retry_after(self):
        self.assertIsNone(parse_retry_after_seconds({'Retry-After': '²'}))
        with tempfile.TemporaryDirectory() as tmp:
            oc_transport = _StubTransport(lambda _url: HttpReply(402, b'billing exhausted'))
            gem_payload = {
                'modelVersion': 'gemini-2.5-flash-lite',
                'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps({'ok': True})}]}}],
            }
            gem_transport = _StubTransport(lambda _url: HttpReply(200, json.dumps(gem_payload).encode()))
            providers = {
                'opencode_api': OpenCodeGoAPIProvider(lambda: 'oc-key', model='glm-5.3', api_usage_authorized=True, transport=oc_transport),
                'gemini': GeminiProvider(
                    lambda: 'gem-key',
                    model='gemini-2.5-flash',
                    api_usage_authorized=True,
                    transport=gem_transport,
                    tier_models={'simple': ['gemini-2.5-flash', 'gemini-2.5-flash-lite']},
                ),
            }
            policy = Policy(
                providers={'api': 'opencode_api', 'api:gemini': 'gemini'},
                models={'opencode_api': {'glm-5.3'}, 'gemini': {'gemini-2.5-flash', 'gemini-2.5-flash-lite'}},
                routing=ROUTING,
            )
            selected: list[tuple[str, str]] = []

            def select_api_model(provider_name, _req, decision, _admitted):
                chosen = 'gemini-2.5-flash-lite' if provider_name == 'gemini' else decision.model
                selected.append((provider_name, chosen))
                return chosen

            runtime = TaskRuntime(
                Path(tmp) / 'select.db',
                providers,
                {'ExampleOrg/Repo': policy},
                provider_ready=lambda name, _owner: (name in providers, 'ready'),
                select_api_model=select_api_model,
            )
            req = {
                'scenario': 'api_failover',
                'objective': 'select api model on handoff',
                'materials': [],
                'output_schema': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok']},
            }
            task = runtime.submit('ExampleOrg/Repo', 'sel-1', req)
            self.assertEqual(task['provider'], 'opencode_api')
            runtime.tick()
            runtime.tick()
            done = runtime.get('ExampleOrg/Repo', task['id'])
            self.assertEqual(done['status'], 'completed')
            self.assertEqual(done['provider'], 'gemini')
            self.assertIn(('gemini', 'gemini-2.5-flash-lite'), selected)

    def test_runtime_handoff_skips_tier_model_mismatch_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            oc_transport = _StubTransport(lambda _url: HttpReply(402, b'billing exhausted'))
            gem_transport = _StubTransport(lambda _url: HttpReply(200, b'{}'))
            providers = {
                'opencode_api': OpenCodeGoAPIProvider(lambda: 'oc-key', model='glm-5.3', api_usage_authorized=True, transport=oc_transport),
                'gemini': GeminiProvider(lambda: 'gem-key', model='gemini-2.5-flash', api_usage_authorized=True, transport=gem_transport),
            }
            policy = Policy(
                providers={'api': 'opencode_api', 'api:gemini': 'gemini'},
                models={'opencode_api': {'glm-5.3'}, 'gemini': {'gemini-2.5-flash'}},
                routing=ROUTING,
            )
            runtime = TaskRuntime(
                Path(tmp) / 'tier_mismatch.db',
                providers,
                {'ExampleOrg/Repo': policy},
                provider_ready=lambda name, _owner: (name in providers, 'ready'),
                allows_tier_model=lambda name, _owner, _tier, _model: name != 'gemini',
            )
            req = {
                'scenario': 'api_failover',
                'objective': 'enforce tier checker on handoff',
                'materials': [],
                'output_schema': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok']},
            }
            task = runtime.submit('ExampleOrg/Repo', 'tm-1', req)
            runtime.tick()
            done = runtime.get('ExampleOrg/Repo', task['id'])
            self.assertEqual(done['status'], 'failed')
            self.assertEqual(done['provider'], 'opencode_api')
            self.assertEqual(len(gem_transport.calls), 0)


if __name__ == '__main__':
    unittest.main()
