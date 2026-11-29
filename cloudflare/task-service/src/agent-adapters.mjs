// Platform-specific asynchronous wake adapters for named agent providers.
// Triggers carry task identifiers only; agents pull materials and report via OAuth MCP.
import {callbackURL} from './webhooks.mjs';

const ENV_KEY = /^[A-Z][A-Z0-9_]{0,127}$/;
const CLAUDE_ROUTINE_PATH = /^\/v1\/claude_code\/routines\/trig_[A-Za-z0-9]+\/fire$/;

const rejected = (message = 'agent trigger rejected') => {
  throw Object.assign(new Error(message), {name: 'SubmissionRejected'});
};

const hasTriggerURL = (item) => typeof item?.url === 'string' && item.url.length > 0;
const EVENT_SLOTS = new Set(['dot', 'muse']);

const AGENT_ADAPTERS = Object.freeze(Object.assign(Object.create(null), {
  dot_events: {
    supportsEventSubscription: true,
    deliveryMode: (name) => (EVENT_SLOTS.has(name) ? 'mcp_events' : 'unavailable'),
    readiness: (_name, item, {hasLiveSubscription}) =>
      (item.enabled !== true ? [false, 'disabled'] : (hasLiveSubscription ? [true, 'ready'] : [false, 'no_subscription'])),
  },
  muse: {
    supportsEventSubscription: true,
    deliveryMode: (name, item) => (hasTriggerURL(item) ? 'webhook_trigger' : (EVENT_SLOTS.has(name) ? 'mcp_events' : 'unavailable')),
    readiness: (_name, item, {env, hasLiveSubscription}) => {
      if (item.enabled !== true) return [false, 'disabled'];
      if (hasTriggerURL(item)) {
        if (typeof item.key_env !== 'string' || !ENV_KEY.test(item.key_env) || !env[item.key_env]) {
          return [false, 'missing_credential'];
        }
        try {
          callbackURL(item.url);
        } catch {
          return [false, 'invalid_trigger'];
        }
        return [true, 'ready'];
      }
      return hasLiveSubscription ? [true, 'ready'] : [false, 'no_subscription'];
    },
    acceptance: 'webhook_triggered',
  },
  grok_webhook: {
    supportsEventSubscription: false,
    deliveryMode: () => 'webhook_trigger',
    readiness: (name, item, {env}) => {
      if (item.enabled !== true) return [false, 'disabled'];
      if (name === 'grokbot' && !env.AI_SERVICE_GROK_READY) return [false, 'grok_not_ready'];
      if (typeof item.key_env !== 'string' || !env[item.key_env]) return [false, 'missing_credential'];
      return [true, 'ready'];
    },
    acceptance: 'routine_started',
  },
  claude_routine: {
    supportsEventSubscription: false,
    deliveryMode: () => 'claude_routine',
    readiness: (_name, item, {env}) => {
      if (item.enabled !== true) return [false, 'disabled'];
      if (typeof item.key_env !== 'string' || !env[item.key_env]) return [false, 'missing_credential'];
      return [true, 'ready'];
    },
    acceptance: 'routine_started',
  },
  claudeduet: {
    supportsEventSubscription: false,
    deliveryMode: () => 'unavailable',
    readiness: () => [false, 'unavailable'],
  },
}));

export function supportsEventSubscriptionType(type) {
  return Boolean(AGENT_ADAPTERS[type]?.supportsEventSubscription);
}

export function eventSubscriptionProviders(env) {
  const configured = env?.AGENT_PROVIDERS ?? {};
  return Object.keys(configured).filter((name) => agentDeliveryMode(env, name) === 'mcp_events');
}

export function agentDeliveryMode(env, name) {
  const item = env?.AGENT_PROVIDERS?.[name];
  if (!item || typeof item !== 'object') return 'unavailable';
  const adapter = AGENT_ADAPTERS[item.type];
  return adapter ? adapter.deliveryMode(name, item) : 'unavailable';
}

export function usesEventSubscription(env, name) {
  return agentDeliveryMode(env, name) === 'mcp_events';
}

export function usesOutboundTrigger(env, name) {
  const mode = agentDeliveryMode(env, name);
  return mode === 'webhook_trigger' || mode === 'claude_routine';
}

export function validateAgentTrigger(env, name) {
  const item = env?.AGENT_PROVIDERS?.[name];
  const mode = agentDeliveryMode(env, name);
  if (!item || item.enabled !== true || (mode !== 'webhook_trigger' && mode !== 'claude_routine')) {
    rejected();
  }
  if (typeof item.key_env !== 'string' || !ENV_KEY.test(item.key_env)) rejected();
  let url;
  try {
    url = new URL(callbackURL(item.url));
  } catch {
    rejected();
  }
  if (mode === 'claude_routine' && (url.origin !== 'https://api.anthropic.com' ||
      !CLAUDE_ROUTINE_PATH.test(url.pathname) || url.search)) {
    rejected();
  }
  const key = env[item.key_env];
  if (typeof key !== 'string' || !key || /[\r\n]/.test(key)) rejected();
  return {mode, type: item.type, url: url.href, key};
}

export function agentReadiness(name, item, {env = {}, hasLiveSubscription = false} = {}) {
  if (!item || typeof item !== 'object') return [false, 'not_configured'];
  const adapter = AGENT_ADAPTERS[item.type];
  if (!adapter) return [false, 'unsupported'];
  return adapter.readiness(name, item, {env, hasLiveSubscription});
}

function buildWakeRequest(config, envelope) {
  const headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + config.key};
  if (config.mode === 'claude_routine') {
    headers['anthropic-version'] = '2026-10-21';
    return {headers, body: JSON.stringify({text: JSON.stringify(envelope)}), acceptance: 'routine_started'};
  }
  const acceptance = AGENT_ADAPTERS[config.type]?.acceptance ?? 'routine_started';
  return {headers, body: JSON.stringify(envelope), acceptance};
}

export async function wakeAgent(env, name, event, remainingSeconds = 30, _existingHandle = null) {
  const config = validateAgentTrigger(env, name);
  const envelope = {type: 'task.requested', ...event, resource: env.PUBLIC_ORIGIN + '/mcp'};
  const {headers, body, acceptance} = buildWakeRequest(config, envelope);
  const reply = await fetch(config.url, {
    method: 'POST',
    headers,
    redirect: 'manual',
    signal: AbortSignal.timeout(Math.max(1, Math.floor(Math.min(30, remainingSeconds) * 1000))),
    body,
  });
  await reply.body?.cancel();
  if (reply.status >= 200 && reply.status < 300) {
    return {task_id: event.task_id, acceptance, model_verification: 'unavailable'};
  }
  // 5xx/timeouts may follow an accepted run; never blindly resubmit.
  if (reply.status >= 500) throw Error('agent trigger acceptance unknown');
  rejected();
}
