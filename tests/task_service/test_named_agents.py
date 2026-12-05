"""Named agent routes preserve optional enablement and worker isolation offline."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_service.auth import Principal
from ai_service.providers import GrokWebhookProvider
from ai_service.events import DotEventProvider
from ai_service.runtime import Policy
from ai_service.server import build_application, validate_configuration
from ai_service.transport import HttpReply

ROOT = Path(__file__).resolve().parents[2]


class NamedAgentTests(unittest.TestCase):
    def test_default_configuration_uses_opencode_dispatch_and_keeps_legacy_disabled(self):
        config = json.loads((ROOT / 'config/quant.example.json').read_text())
        validate_configuration({**config, 'enabled': True})
        self.assertEqual(
            set(config['providers']),
            {'opencode', 'opencode-go', 'clauderoutine', 'claudeduet', 'spark', 'muse',
             'grokbot', 'dot', 'openai', 'claude', 'gemini', 'chatgpt-plan'},
        )
        opencode = config['providers']['opencode']
        self.assertEqual(opencode['type'], 'github_dispatch')
        self.assertTrue(opencode['enabled'])
        self.assertEqual(
            opencode['url'],
            'https://api.github.com/repos/example-org/ExampleProject/actions/workflows/opencode-agent.yml/dispatches',
        )
        self.assertEqual(opencode['ref'], 'main')
        self.assertEqual(opencode['key_env'], 'AI_SERVICE_GITHUB_DISPATCH_TOKEN')
        # Legacy providers remain registered for compatibility but stay disabled.
        self.assertFalse(config['providers']['clauderoutine']['enabled'])
        self.assertEqual(config['providers']['clauderoutine']['type'], 'claude_routine')
        for dormant in ('claudeduet', 'spark', 'muse', 'grokbot', 'dot'):
            self.assertFalse(config['providers'][dormant]['enabled'])
            self.assertNotIn('url', config['providers'][dormant])
            self.assertNotIn('key_env', config['providers'][dormant])
        for pull_name in ('claudeduet', 'spark'):
            self.assertEqual(config['providers'][pull_name]['capabilities'], {'image_input': False})
        self.assertEqual(config['providers']['muse']['type'], 'muse')
        self.assertEqual(config['providers']['grokbot']['type'], 'grok_webhook')
        self.assertEqual(config['providers']['dot']['type'], 'dot_events')
        for api_name in ('opencode-go', 'openai', 'claude', 'gemini'):
            self.assertFalse(config['providers'][api_name]['enabled'])
            self.assertFalse(config['providers'][api_name]['api_usage_authorized'])
        self.assertFalse(config['providers']['chatgpt-plan']['plan_usage_authorized'])
        for project in config['projects'].values():
            self.assertEqual(project['providers'], {
                'agent': 'opencode', 'agent:opencode': 'opencode',
                'agent:clauderoutine': 'clauderoutine',
                'agent:claudeduet': 'claudeduet',
                'api': 'opencode-go', 'api:opencode-go': 'opencode-go',
                'api:openai': 'openai', 'api:claude': 'claude',
                'api:gemini': 'gemini', 'api:chatgpt-plan': 'chatgpt-plan',
            })
            self.assertEqual(project['max_timeout_seconds'], 21600)
            for tier, expected in (
                ('simple', ('-fast', 'low')),
                ('standard', ('', 'medium')),
                ('complex', ('-strong', 'high')),
            ):
                suffix, effort = expected
                for name in ('opencode', 'clauderoutine', 'claudeduet', 'spark'):
                    entry = project['routing']['complexity_tiers'][tier][name]
                    self.assertEqual(entry['model'], f'configured-{name}{suffix}')
                    self.assertEqual(entry['reasoning_effort'], effort)
            for name, scenario in project['routing']['scenarios'].items():
                self.assertNotIn('spark', scenario['providers'])
                if scenario['mode'] == 'agent':
                    self.assertEqual(scenario['providers'], ['opencode'])
                elif scenario['mode'] == 'auto':
                    self.assertEqual(scenario['providers'], ['opencode-go', 'opencode'])
                else:
                    self.assertEqual(scenario['providers'], ['opencode-go'])

    def test_worker_example_enables_opencode_and_disables_legacy_slots(self):
        config = json.loads((ROOT / 'cloudflare/task-service/wrangler.example.jsonc').read_text())
        providers = config['vars']['AGENT_PROVIDERS']
        self.assertEqual(
            set(providers),
            {'opencode', 'clauderoutine', 'claudeduet', 'spark', 'muse', 'grokbot', 'dot'},
        )
        self.assertTrue(providers['opencode']['enabled'])
        self.assertEqual(providers['opencode']['type'], 'github_dispatch')
        for name in ('clauderoutine', 'claudeduet', 'spark', 'muse', 'grokbot', 'dot'):
            self.assertFalse(providers[name]['enabled'])
        self.assertEqual(providers['clauderoutine']['type'], 'claude_routine')
        self.assertEqual(providers['claudeduet']['type'], 'claudeduet')
        self.assertEqual(providers['spark']['type'], 'gemini_spark')
        for name in ('claudeduet', 'spark'):
            self.assertEqual(providers[name]['capabilities'], {'image_input': False})
            self.assertNotIn('poll', providers[name])
        self.assertEqual(config['vars']['API_PROVIDERS']['opencode-go']['type'], 'opencode_go')
        self.assertFalse(config['vars']['API_PROVIDERS']['opencode-go']['enabled'])
        self.assertEqual(config['vars']['AUTH_CLIENTS'], {})
        self.assertEqual(config['vars']['ADMISSIONS_JSON'], '[]')

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = json.loads((ROOT / 'tests/fixtures/legacy-provider-config.json').read_text())
        self.assertFalse(self.config['enabled'])
        self.config.update(enabled=True, state_path=str(Path(temporary.name) / 'tasks.sqlite'))
        self.project = next(iter(self.config['projects']))
        self.request = {'mode': 'agent', 'profile': 'grokbot', 'model': 'configured-grokbot',
                        'objective': 'Synthetic advisory only', 'materials': ['synthetic'],
                        'output_schema': {'type': 'object'}}

    def build(self):
        # Never consume the real environment, even if the binding happens to exist.
        with patch('ai_service.server.os.environ.get', return_value='synthetic-test-only') as env:
            app = build_application(self.config)
        env.assert_called_once_with('AI_SERVICE_GROKBOT_WEBHOOK_KEY')
        return app

    def test_examples_load_enabled_grokbot_and_leave_scaffolds_unavailable(self):
        app = self.build()
        self.assertIsInstance(app.runtime.providers['grokbot'], GrokWebhookProvider)
        self.assertNotIn('claudeduet', app.runtime.providers)
        self.assertNotIn('muse', app.runtime.providers)
        with self.assertRaises(PermissionError):
            app.runtime.submit(self.project, 'duet-disabled',
                {**self.request, 'profile': 'claudeduet', 'model': 'configured-claudeduet'})
        with self.assertRaises(PermissionError):
            app.runtime.submit(self.project, 'muse-disabled',
                {**self.request, 'profile': 'muse', 'model': 'configured-muse'})
        self.assertEqual(app.runtime.policies[self.project].providers['agent'], 'dot')
        self.assertEqual(app.runtime.policies[self.project].providers['agent:second-opinion'], 'grok')
        for name in ('grokbot', 'claudeduet', 'muse'):
            grant = next(g for g in self.config['grants'] if g.get('provider') == name)
            self.assertEqual(set(grant['scopes']) & {'tasks:read', 'tasks:work'},
                             {'tasks:read', 'tasks:work'})
            self.assertIn(name.upper(), grant['claims']['azp'])
        muse_grant = next(g for g in self.config['grants'] if g.get('provider') == 'muse')
        self.assertIn('events:subscribe', muse_grant['scopes'])

    def test_duet_cannot_be_enabled_as_a_claude_code_routine(self):
        self.config['providers']['claudeduet']['enabled'] = True
        with patch('ai_service.server.os.environ.get', side_effect=AssertionError('credential read')):
            with self.assertRaisesRegex(ValueError, 'pull_poll agents are served by the Cloudflare Worker only'):
                validate_configuration(self.config)
            with self.assertRaises(ValueError):
                build_application(self.config)

    def test_pull_poll_provider_configuration_rules(self):
        base = copy.deepcopy(self.config)
        base['providers']['spark'] = {
            'type': 'gemini_spark', 'enabled': False,
            'poll': {'claim_timeout_seconds': 60, 'stale_after_seconds': 60},
            'capabilities': {'image_input': True},
        }
        with patch('ai_service.server.os.environ.get', side_effect=AssertionError('credential read')):
            validate_configuration(base)
        for change, message in (
            ({'url': 'https://example.test/x'}, 'url or key_env'),
            ({'key_env': 'K'}, 'url or key_env'),
            ({'unknown': True}, 'unknown pull_poll'),
            ({'poll': {'claim_timeout_seconds': 59}}, 'invalid poll.claim_timeout_seconds'),
            ({'poll': {'stale_after_seconds': 604801}}, 'invalid poll.stale_after_seconds'),
            ({'poll': {'unknown': 1}}, 'unknown poll fields'),
            ({'capabilities': {'image_input': 'yes'}}, 'boolean'),
        ):
            candidate = copy.deepcopy(base)
            candidate['providers']['spark'].update(change)
            with self.assertRaisesRegex(ValueError, message):
                validate_configuration(candidate)
        enabled = copy.deepcopy(base)
        enabled['providers']['spark']['enabled'] = True
        with patch('ai_service.server.os.environ.get', side_effect=AssertionError('credential read')):
            with self.assertRaisesRegex(ValueError, 'pull_poll agents are served by the Cloudflare Worker only'):
                validate_configuration(enabled)

    def test_muse_event_provider_needs_no_cursor_credential(self):
        self.config['providers']['muse']['enabled'] = True
        self.config['providers']['grokbot']['enabled'] = False
        with patch('ai_service.server.os.environ.get', side_effect=AssertionError('credential read')):
            app = build_application(self.config)
        self.assertIsInstance(app.runtime.providers['muse'], DotEventProvider)
        self.assertEqual(app.event_bus('muse').provider_name, 'muse')

    def test_routed_muse_claim_report_uses_event_subscription(self):
        self.config['providers']['muse']['enabled'] = True
        self.config['providers']['grokbot']['enabled'] = False
        with patch('ai_service.server.os.environ.get', side_effect=AssertionError('credential read')):
            app = build_application(self.config)
        bus = app.event_bus('muse')
        bus.has_active = lambda owner: owner == self.project
        request = {**self.request, 'profile': 'muse', 'model': 'configured-muse'}
        task = app.runtime.submit(self.project, 'muse-task', request)
        app.runtime.tick()
        record = app.runtime.get(self.project, task['id'])
        self.assertEqual(record['status'], 'running')
        self.assertEqual(record['handle']['acceptance'], 'event_pending')
        scopes = frozenset({'tasks:read', 'tasks:work', 'events:subscribe'})
        worker = Principal('muse-worker', self.project, scopes, 'muse')
        claimed = app.runtime.claim(self.project, task['id'], worker.provider, worker.identity, 'attempt')
        app.runtime.report(self.project, task['id'], worker.provider, worker.identity, 'attempt',
                           claimed['revision'], 'completed', {})
        self.assertEqual(app.worker(worker, task['id'])['status'], 'completed')

    def test_grokbot_requires_explicit_enablement_and_credential(self):
        for enabled in (None, False):
            c = copy.deepcopy(self.config)
            c['providers']['grokbot']['enabled'] = enabled
            with patch('ai_service.server.os.environ.get', side_effect=AssertionError('credential read')):
                app = build_application(c)
            self.assertNotIn('grokbot', app.runtime.providers)
        with patch('ai_service.server.os.environ.get', return_value=None):
            with self.assertRaises(ValueError):
                build_application(self.config)

    def test_routed_grokbot_claim_report_and_provider_project_model_boundaries(self):
        app = self.build()
        calls = []
        class Transport:
            def request(self, url, **kwargs):
                calls.append(json.loads(kwargs['body']))
                return HttpReply(200, b'')
        app.runtime.providers['grokbot']._transport = Transport()
        task = app.runtime.submit(self.project, 'grokbot-task', self.request)
        app.runtime.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(set(calls[0]), {'type', 'task_id', 'project', 'resource', 'change', 'revision'})
        self.assertEqual(app.runtime.get(self.project, task['id'])['status'], 'running')
        scopes = frozenset({'tasks:read', 'tasks:work'})
        worker = Principal('grokbot-worker', self.project, scopes, 'grokbot')
        for wrong in ('dot', 'grok', 'claude', 'claudeduet', 'muse'):
            with self.subTest(provider=wrong), self.assertRaises(PermissionError):
                app.worker(Principal('other-worker', self.project, scopes, wrong), task['id'])
        with self.assertRaises(PermissionError):
            app.project_context(worker, 'other-org/OtherProject')
        with self.assertRaises(PermissionError):
            app.require(worker, 'tasks:submit')
        with self.assertRaises(PermissionError):
            app.runtime.submit(self.project, 'wrong-model', {**self.request, 'model': 'unapproved'})
        app.runtime.policies[self.project + 'Unadmitted'] = Policy({'agent': 'dot'}, {'dot': {'configured-dot'}})
        with self.assertRaises(PermissionError):
            app.runtime.submit(self.project + 'Unadmitted', 'wrong-profile', self.request)
        claimed = app.runtime.claim(self.project, task['id'], worker.provider, worker.identity, 'attempt')
        app.runtime.report(self.project, task['id'], worker.provider, worker.identity, 'attempt',
                           claimed['revision'], 'completed', {})
        self.assertEqual(app.worker(worker, task['id'])['status'], 'completed')
