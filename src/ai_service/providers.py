"""Native persistent-agent triggers. Results arrive through authenticated tools."""
from __future__ import annotations

from urllib.parse import urlsplit

from .health import classify_rejection_cooldown, parse_retry_after_seconds
from .runtime import SubmissionRejected
from .transport import PublicHTTPS, json_body


class WebhookTriggerProvider:
    """Generic asynchronous outbound webhook trigger for named agent platforms."""
    mode = 'agent'
    callback_driven = True
    acceptance = 'webhook_triggered'

    def __init__(self, webhook_url, key, task_resource, *, transport=None):
        parsed = urlsplit(webhook_url)
        resource = urlsplit(task_resource)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError('agent webhook must be a configured HTTPS URL')
        if resource.scheme != 'https' or not resource.hostname or resource.username or resource.password:
            raise ValueError('task resource must be HTTPS')
        if not isinstance(key, str) or not key or '\r' in key or '\n' in key:
            raise ValueError('agent webhook key is required')
        self._url, self._key = webhook_url, key
        self._resource = task_resource
        self._transport = transport or PublicHTTPS()

    def submit(self, request, *, task_id, owner):
        # The fixed agent reads the task through project-scoped OAuth MCP tools.
        # No credentials, business materials or executable instructions in the trigger.
        self.notify(task_id=task_id, owner=owner, change='requested', revision=1)
        return {'task_id': task_id, 'acceptance': self.acceptance,
                'model_verification': 'unavailable'}

    def notify(self, *, task_id, owner, change, revision, handle=None):
        reply = self._transport.request(self._url,
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self._key},
            body=json_body({'type': 'task.requested', 'task_id': task_id,
                            'project': owner, 'resource': self._resource,
                            'change': change, 'revision': revision}))
        if reply.status >= 500:
            raise RuntimeError('agent trigger acceptance unknown')
        if not (200 <= reply.status < 300):
            raise SubmissionRejected(
                'agent webhook rejected the trigger',
                http_status=reply.status,
                cooldown_reason=classify_rejection_cooldown(reply.status),
                retry_after_seconds=parse_retry_after_seconds(getattr(reply, 'headers', None)),
            )

    def cancel(self, handle):
        # No documented native cancellation API. The task tool exposes cancel_requested;
        # only the authenticated execution attempt can confirm it stopped.
        return None


class MuseWebhookProvider(WebhookTriggerProvider):
    """Muse Wonder asynchronous webhook trigger adapter."""
    acceptance = 'webhook_triggered'


class GrokWebhookProvider(WebhookTriggerProvider):
    acceptance = 'routine_started'

    def notify(self, *, task_id, owner, change, revision, handle=None):
        reply = self._transport.request(self._url,
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self._key},
            body=json_body({'type': 'task.requested', 'task_id': task_id,
                            'project': owner, 'resource': self._resource,
                            'change': change, 'revision': revision}))
        if reply.status >= 500:
            raise RuntimeError('routine acceptance unknown')
        if reply.status != 200:
            # Cursor explicitly documents non-200 as "a run did not start".
            raise SubmissionRejected(
                'native routine rejected the trigger',
                http_status=reply.status,
                cooldown_reason=classify_rejection_cooldown(reply.status),
                retry_after_seconds=parse_retry_after_seconds(getattr(reply, 'headers', None)),
            )


class ClaudeRoutineProvider(GrokWebhookProvider):
    """Claude Code subscription routine, not an Anthropic inference API key."""

    def __init__(self, webhook_url, key, task_resource, *, transport=None):
        import re
        parsed = urlsplit(webhook_url)
        if (parsed.scheme != 'https' or parsed.netloc != 'api.anthropic.com'
                or re.fullmatch(r'/v1/claude_code/routines/trig_[A-Za-z0-9]+/fire', parsed.path) is None
                or parsed.query or parsed.fragment):
            raise ValueError('Claude routine must use the official fire endpoint')
        super().__init__(webhook_url, key, task_resource, transport=transport)

    def notify(self, *, task_id, owner, change, revision, handle=None):
        event = {'type': 'task.requested', 'task_id': task_id, 'project': owner,
                 'resource': self._resource, 'change': change, 'revision': revision}
        reply = self._transport.request(self._url,
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self._key,
                     'anthropic-version': '2026-10-21'},
            body=json_body({'text': json_body(event).decode('utf-8')}))
        if reply.status >= 500:
            raise RuntimeError('routine acceptance unknown')
        if reply.status != 200:
            raise SubmissionRejected(
                'native routine rejected the trigger',
                http_status=reply.status,
                cooldown_reason=classify_rejection_cooldown(reply.status),
                retry_after_seconds=parse_retry_after_seconds(getattr(reply, 'headers', None)),
            )


class GitHubDispatchProvider(WebhookTriggerProvider):
    """GitHub Actions workflow_dispatch outbound trigger for headless agent workers."""
    acceptance = 'workflow_dispatched'

    def __init__(self, webhook_url, key, task_resource, *, ref='main', transport=None):
        import re
        parsed = urlsplit(webhook_url)
        path_re = r'/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/workflows/[A-Za-z0-9_.-]+/dispatches'
        if (parsed.scheme != 'https' or parsed.netloc != 'api.github.com'
                or re.fullmatch(path_re, parsed.path) is None
                or parsed.query or parsed.fragment):
            raise ValueError('GitHub dispatch must use the official workflow_dispatch endpoint')
        if (not isinstance(ref, str)
                or re.fullmatch(r'[A-Za-z0-9._/-]{1,128}', ref) is None
                or '..' in ref or ref.startswith('/') or ref.endswith('/')):
            raise ValueError('invalid GitHub dispatch ref')
        self._ref = ref
        super().__init__(webhook_url, key, task_resource, transport=transport)

    def notify(self, *, task_id, owner, change, revision, handle=None):
        inputs = {
            'task_id': str(task_id),
            'project': str(owner),
            'revision': str(revision),
            'change': str(change),
            'resource': str(self._resource),
        }
        reply = self._transport.request(
            self._url,
            headers={
                'Accept': 'application/vnd.github+json',
                'Content-Type': 'application/json',
                'Authorization': 'Bearer ' + self._key,
                'X-GitHub-Api-Version': '2022-11-28',
                'User-Agent': 'ai-task-service',
            },
            body=json_body({'ref': self._ref, 'inputs': inputs}),
        )
        if reply.status >= 500:
            raise RuntimeError('agent trigger acceptance unknown')
        if not (200 <= reply.status < 300):
            raise SubmissionRejected(
                'GitHub workflow dispatch rejected the trigger',
                http_status=reply.status,
                cooldown_reason=classify_rejection_cooldown(reply.status),
                retry_after_seconds=parse_retry_after_seconds(getattr(reply, 'headers', None)),
            )

