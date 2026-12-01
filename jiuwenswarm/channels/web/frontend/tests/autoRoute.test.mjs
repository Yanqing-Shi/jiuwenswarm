import assert from 'node:assert/strict';
import test from 'node:test';

import {
  afterRouteDecision,
  decideAutoRoute,
  isRetryableRouterFailure,
  isRouterFailure,
  MODE_ROUTE_RETRY_DELAYS_MS,
  parseAutoRouteSettings,
  requestModeRoute,
  requestModeRouteWithRetry,
  routeModeOf,
  serializeAutoRouteSettings,
} from '../node_modules/.cache/session-mode-commit/features/sessionMode/autoRoute.js';

function codedError(code) {
  return Object.assign(new Error(code ?? 'lost'), code ? { code } : {});
}

/**
 * A `request` that records its calls and answers `mode.route` with `answer` (or throws it).
 * Further arguments answer the calls after the first; the last one repeats.
 */
function router(...answers) {
  const calls = [];
  const request = async (method, params, options) => {
    const answer = answers[Math.min(calls.length, answers.length - 1)];
    calls.push({ method, params, options });
    if (answer instanceof Error) throw answer;
    return answer;
  };
  return { request, calls };
}

/** A `sleep` that returns at once and records the waits it was asked for. */
function recordedSleep(onSleep) {
  const waits = [];
  const sleep = async (ms) => {
    waits.push(ms);
    onSleep?.(waits.length);
  };
  return { sleep, waits };
}

function deps(request, { alert = true, confirm } = {}) {
  const asked = [];
  return {
    asked,
    request,
    // No real waiting between attempts.
    retry: { sleep: async () => {} },
    alert: typeof alert === 'function' ? alert : () => alert,
    confirm: async (confirmation) => {
      asked.push(confirmation);
      return confirm ?? false;
    },
  };
}

test('"auto" is off and "alert" is on until the user chooses otherwise', () => {
  const defaults = { auto: false, alert: true };
  for (const raw of [null, undefined, '', 'not json', '3', 'null', '[]', '{"auto":"yes","alert":1}']) {
    assert.deepEqual(parseAutoRouteSettings(raw), defaults, String(raw));
  }
  assert.deepEqual(parseAutoRouteSettings('{"auto":true}'), { auto: true, alert: true });
  assert.deepEqual(parseAutoRouteSettings('{"auto":true,"alert":false,"other":1}'), { auto: true, alert: false });
  const chosen = { auto: true, alert: false };
  assert.deepEqual(parseAutoRouteSettings(serializeAutoRouteSettings(chosen)), chosen);
});

test('the route of a mode is its Agent or Team part', () => {
  assert.equal(routeModeOf('agent.work.normal'), 'agent');
  assert.equal(routeModeOf('team.code.plan'), 'team');
  assert.equal(routeModeOf(' Team '), 'team');
  for (const other of ['auto_harness', '', 'work.team', undefined, null, 3]) {
    assert.equal(routeModeOf(other), undefined, String(other));
  }
});

test('a saved conversation is routed by its id, a new one by the mode it would be created with', async () => {
  const saved = router({ route: 'team', reason: 'needs several workers', confidence: 0.8 });
  assert.deepEqual(
    await requestModeRoute(saved.request, { sessionId: 'web_1', query: 'build it', draftMode: 'agent.work.normal' }),
    { status: 'decided', route: 'team', reason: 'needs several workers', confidence: 0.8 },
  );
  assert.equal(saved.calls.length, 1);
  assert.equal(saved.calls[0].method, 'mode.route');
  assert.deepEqual(saved.calls[0].params, { query: 'build it', session_id: 'web_1' });
  assert.ok(saved.calls[0].options.timeoutMs > 3000, 'the client waits longer than the server waits for the router');

  const draft = router({ route: 'agent' });
  assert.deepEqual(
    await requestModeRoute(draft.request, { query: 'hello', draftMode: 'team.code.plan' }),
    { status: 'decided', route: 'agent', reason: '', confidence: null },
  );
  assert.deepEqual(draft.calls[0].params, { query: 'hello', current_mode: 'team.code.plan' });
});

test('an answer without a usable route, or a refused request, is no decision', async () => {
  for (const payload of [{}, { route: 'auto' }, { route: 3 }, null, undefined]) {
    const outcome = await requestModeRoute(router(payload).request, { sessionId: 'web_1', query: 'q' });
    assert.equal(outcome.status, 'unavailable', JSON.stringify(payload));
    assert.equal(outcome.code, 'ROUTER_BAD_ANSWER');
  }
  const refused = await requestModeRoute(router(codedError('ROUTER_UNAVAILABLE')).request, { sessionId: 'web_1', query: 'q' });
  assert.equal(refused.status, 'unavailable');
  assert.equal(refused.code, 'ROUTER_UNAVAILABLE');
  const lost = await requestModeRoute(router(codedError()).request, { sessionId: 'web_1', query: 'q' });
  assert.deepEqual([lost.status, lost.code], ['unavailable', undefined]);
});

test('a router that should have answered and did not is a failure; a conversation it does not decide for is not', () => {
  const unavailable = (code) => ({ status: 'unavailable', code, error: codedError(code) });
  // With "auto" on these hold the prompt back. A server whose router was turned off is one of them.
  for (const code of [
    'ROUTER_UNAVAILABLE', 'ROUTER_BAD_ANSWER', 'ROUTER_DISABLED', 'REQUEST_TIMEOUT', 'WS_DISCONNECTED', 'INTERNAL_ERROR',
    undefined,
  ]) {
    assert.equal(isRouterFailure(unavailable(code)), true, String(code));
  }
  // The conversation is not one the router decides for, or nothing can be sent at all.
  for (const code of ['BAD_REQUEST', 'NOT_FOUND', 'MODE_UNKNOWN', 'WS_NOT_READY']) {
    assert.equal(isRouterFailure(unavailable(code)), false, code);
  }
  assert.equal(isRouterFailure({ status: 'decided', route: 'team', reason: '', confidence: null }), false);
});

test('a router that gave no answer is asked again, up to three times, and the first decision ends it', async () => {
  const input = { sessionId: 'web_1', query: 'q' };
  const down = codedError('ROUTER_UNAVAILABLE');
  assert.deepEqual(MODE_ROUTE_RETRY_DELAYS_MS, [1000, 3000]);

  // Slow first answer after a router start: the second attempt decides.
  const slowStart = router(down, { route: 'team', reason: 'r' });
  const first = recordedSleep();
  const decided = await requestModeRouteWithRetry(slowStart.request, input, { sleep: first.sleep });
  assert.deepEqual([decided.status, decided.route], ['decided', 'team']);
  assert.equal(slowStart.calls.length, 2);
  assert.deepEqual(first.waits, [1000]);

  const thirdTime = router(down, codedError(), { route: 'agent' });
  const second = recordedSleep();
  assert.equal((await requestModeRouteWithRetry(thirdTime.request, input, { sleep: second.sleep })).route, 'agent');
  assert.equal(thirdTime.calls.length, 3);
  assert.deepEqual(second.waits, [1000, 3000]);

  // Never answers: the last failure comes back once the attempts are used up.
  const dead = router(down);
  const third = recordedSleep();
  const failed = await requestModeRouteWithRetry(dead.request, input, { sleep: third.sleep });
  assert.deepEqual([failed.status, failed.code], ['unavailable', 'ROUTER_UNAVAILABLE']);
  assert.equal(dead.calls.length, 3);
  assert.deepEqual(third.waits, [1000, 3000]);
  // Every attempt is the same question.
  assert.deepEqual(dead.calls.map((call) => call.params), Array(3).fill({ session_id: 'web_1', query: 'q' }));

  // An answer needs no second request.
  const up = router({ route: 'team' });
  const none = recordedSleep();
  await requestModeRouteWithRetry(up.request, input, { sleep: none.sleep });
  assert.deepEqual([up.calls.length, none.waits.length], [1, 0]);
  // `delaysMs` sets how often: an empty list asks once.
  const once = router(down);
  await requestModeRouteWithRetry(once.request, input, { delaysMs: [], sleep: none.sleep });
  assert.equal(once.calls.length, 1);
});

test('asking again is only for a router that may answer next time', async () => {
  const unavailable = (code) => ({ status: 'unavailable', code, error: codedError(code) });
  for (const code of ['ROUTER_UNAVAILABLE', 'REQUEST_TIMEOUT', 'WS_DISCONNECTED', 'INTERNAL_ERROR', undefined]) {
    assert.equal(isRetryableRouterFailure(unavailable(code)), true, String(code));
  }
  // No router address on this server; the router answered, and would answer the same again;
  // the conversation is not one the router decides for.
  for (const code of ['ROUTER_DISABLED', 'ROUTER_BAD_ANSWER', 'BAD_REQUEST', 'NOT_FOUND', 'MODE_UNKNOWN', 'WS_NOT_READY']) {
    assert.equal(isRetryableRouterFailure(unavailable(code)), false, code);
    const asked = router(codedError(code));
    const waited = recordedSleep();
    const outcome = await requestModeRouteWithRetry(asked.request, { sessionId: 'web_1', query: 'q' }, { sleep: waited.sleep });
    assert.deepEqual([outcome.status, outcome.code], ['unavailable', code]);
    assert.deepEqual([asked.calls.length, waited.waits.length], [1, 0], code);
  }
  assert.equal(isRetryableRouterFailure({ status: 'decided', route: 'team', reason: '', confidence: null }), false);
  // An answer without a route is a bad answer: asked once.
  const empty = router({});
  await requestModeRouteWithRetry(empty.request, { sessionId: 'web_1', query: 'q' }, { sleep: async () => {} });
  assert.equal(empty.calls.length, 1);
});

test('asking again stops once nobody waits for the answer', async () => {
  const input = { sessionId: 'web_1', query: 'q' };
  const down = codedError('ROUTER_UNAVAILABLE');

  // "auto" was switched off, or the prompt left, while the first request was out.
  const gone = router(down);
  const idle = recordedSleep();
  const outcome = await requestModeRouteWithRetry(gone.request, input, { sleep: idle.sleep, keepTrying: () => false });
  assert.equal(outcome.code, 'ROUTER_UNAVAILABLE');
  assert.deepEqual([gone.calls.length, idle.waits.length], [1, 0]);

  // The same during the wait before the second attempt.
  let wanted = true;
  const leftWhileWaiting = router(down);
  const during = recordedSleep(() => { wanted = false; });
  await requestModeRouteWithRetry(leftWhileWaiting.request, input, { sleep: during.sleep, keepTrying: () => wanted });
  assert.deepEqual([leftWhileWaiting.calls.length, during.waits], [1, [1000]]);
});

test('a decision that needed a second attempt is used like any other', async () => {
  const d = deps(router(codedError('ROUTER_UNAVAILABLE'), { route: 'team', reason: 'needs a team' }).request, { alert: false });
  const decision = await decideAutoRoute(d, { sessionId: 'web_1', query: 'q', currentMode: 'agent' });
  assert.equal(decision.target, 'team');
  assert.equal(decision.outcome.status, 'decided');
});

test('a decision for the current mode sends; another mode asks with "alert" and switches without it', () => {
  for (const alert of [true, false]) {
    assert.equal(afterRouteDecision({ route: 'agent', currentMode: 'agent', alert }), 'send');
    assert.equal(afterRouteDecision({ route: 'team', currentMode: 'team', alert }), 'send');
  }
  assert.equal(afterRouteDecision({ route: 'team', currentMode: 'agent', alert: true }), 'confirm');
  assert.equal(afterRouteDecision({ route: 'agent', currentMode: 'team', alert: true }), 'confirm');
  assert.equal(afterRouteDecision({ route: 'team', currentMode: 'agent', alert: false }), 'switch');
  assert.equal(afterRouteDecision({ route: 'agent', currentMode: 'team', alert: false }), 'switch');
});

test('the router keeping the current mode runs the prompt without asking', async () => {
  const { request } = router({ route: 'agent' });
  const d = deps(request);
  const decision = await decideAutoRoute(d, { sessionId: 'web_1', query: 'q', currentMode: 'agent' });
  assert.equal(decision.target, null);
  assert.equal(decision.outcome.status, 'decided');
  assert.deepEqual(d.asked, []);
});

test('with "alert", Accept switches and Deny keeps the current mode', async () => {
  const { request } = router({ route: 'team', reason: 'needs several workers' });
  const accepted = deps(request, { confirm: true });
  assert.equal(
    (await decideAutoRoute(accepted, { sessionId: 'web_1', query: 'build it', currentMode: 'agent' })).target,
    'team',
  );
  assert.deepEqual(accepted.asked, [
    { currentMode: 'agent', targetMode: 'team', reason: 'needs several workers', query: 'build it' },
  ]);

  const denied = deps(request, { confirm: false });
  const decision = await decideAutoRoute(denied, { sessionId: 'web_1', query: 'build it', currentMode: 'agent' });
  assert.equal(decision.target, null);
  assert.equal(decision.outcome.route, 'team', 'the prompt still runs: the decision is kept for the caller');
  assert.equal(denied.asked.length, 1);
});

test('without "alert" the switch is decided without asking', async () => {
  const { request } = router({ route: 'agent' });
  const d = deps(request, { alert: false });
  assert.equal((await decideAutoRoute(d, { sessionId: 'web_1', query: 'q', currentMode: 'team' })).target, 'agent');
  assert.deepEqual(d.asked, []);
});

test('"alert" is read when the answer arrives, not when the prompt was sent', async () => {
  let alert = true;
  const request = async () => {
    alert = false; // unchecked while the router was answering
    return { route: 'team' };
  };
  const d = deps(request, { alert: () => alert });
  assert.equal((await decideAutoRoute(d, { sessionId: 'web_1', query: 'q', currentMode: 'agent' })).target, 'team');
  assert.deepEqual(d.asked, []);
});

test('no decision keeps the current mode and asks nothing', async () => {
  for (const answer of [codedError('ROUTER_UNAVAILABLE'), codedError('BAD_REQUEST'), codedError(), {}]) {
    const d = deps(router(answer).request);
    const decision = await decideAutoRoute(d, { sessionId: 'web_1', query: 'q', currentMode: 'agent' });
    assert.equal(decision.target, null);
    assert.equal(decision.outcome.status, 'unavailable');
    assert.deepEqual(d.asked, []);
  }
});
