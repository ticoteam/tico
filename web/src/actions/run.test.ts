import type { AnyRouter } from '@tanstack/react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as z from 'zod/mini';
import { ApiError } from '@/api/client';
import { flight, waitForTarget, wash } from '@/motion';
import { bind } from './bind';
import { runIn, showIn } from './run';
import { defineAction, type AnyAction } from './types';

// the real module, so feature actions that set up their queries on load still find what they use
vi.mock('@/data', async (real) => ({ ...(await real<object>()), queryClient: {} }));
vi.mock('@/motion', async (real) => ({ ...(await real<object>()), flight: vi.fn(), waitForTarget: vi.fn(), wash: vi.fn() }));
vi.mock('@/live', async (real) => ({ ...(await real<object>()), onTopic: vi.fn(() => () => {}) }));
vi.mock('@/search', async (real) => ({ ...(await real<object>()), openSearch: vi.fn() }));

const router = {} as AnyRouter;
const did = vi.fn();
const setOwner = defineAction({
  id: 'task.setOwner',
  title: 'Give a task to someone',
  kind: 'change',
  input: z.strictObject({ task: z.int().check(z.minimum(1)), owner: z.string().check(z.minLength(1)) }),
  can: (_ctx, { task }) => task !== 13,
  run: (_ctx, i) => did(i),
  show: () => did('show'),
  did: ({ task }) => `Gave #${task} away`,
  target: ({ task }) => ({ kind: 'task', id: task }),
});
const actions = new Map<string, AnyAction>([[setOwner.id, setOwner as AnyAction]]);
const dotEl = { id: 'dot' } as unknown as Element;
const dot = { el: vi.fn<() => Element | null>() };
bind({ dot: dot.el });
const row = { id: 'row' } as unknown as Element;

beforeEach(() => {
  vi.clearAllMocks();
  // the app's own wait for the target: under vitest a run looks once (run.ts)
  vi.stubEnv('MODE', 'production');
  dot.el.mockReturnValue(dotEl);
  vi.mocked(waitForTarget).mockResolvedValue(row);
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('run', () => {
  it.each(['click', 'key', 'search'] as const)('runs from %s without a flight', async (via) => {
    const r = await runIn(actions, 'task.setOwner', { task: 412, owner: 'agent:qa' }, via, router);
    expect(r).toEqual({ ok: true, did: 'Gave #412 away' });
    expect(did).toHaveBeenCalledWith({ task: 412, owner: 'agent:qa' });
    expect(waitForTarget).not.toHaveBeenCalled();
    expect(flight).not.toHaveBeenCalled();
  });

  it('from Tico, flies from the Dot to the target once the change lands', async () => {
    const r = await runIn(actions, 'task.setOwner', { task: 412, owner: 'agent:qa' }, 'tico', router);
    expect(r.ok).toBe(true);
    expect(waitForTarget).toHaveBeenCalledWith('task', 412, 1500, { show: false, label: 'Gave #412 away' });
    expect(flight).toHaveBeenCalledWith(dotEl, row, { kind: 'edit', label: 'Gave #412 away' });
  });

  it('from Tico with no Dot drawn, washes the target instead', async () => {
    dot.el.mockReturnValue(null);
    await runIn(actions, 'task.setOwner', { task: 412, owner: 'agent:qa' }, 'tico', router);
    expect(flight).not.toHaveBeenCalled();
    expect(wash).toHaveBeenCalledWith(row);
  });

  it('from Tico with no target on screen, still succeeds and does not fly', async () => {
    vi.mocked(waitForTarget).mockResolvedValue(null);
    const r = await runIn(actions, 'task.setOwner', { task: 412, owner: 'agent:qa' }, 'tico', router);
    expect(r.ok).toBe(true);
    expect(flight).not.toHaveBeenCalled();
  });

  it('once the change is made, a throw finding the target or wording the result does not turn it into a failure', async () => {
    const odd = defineAction({
      ...setOwner,
      id: 'task.odd',
      did: () => {
        throw new Error('no words');
      },
      target: () => {
        throw new Error('no target');
      },
    });
    const only = new Map<string, AnyAction>([[odd.id, odd as AnyAction]]);
    const input = { task: 412, owner: 'agent:qa' };
    expect(await runIn(only, 'task.odd', input, 'tico', router)).toEqual({ ok: true, did: 'Give a task to someone' });
    expect(await showIn(only, 'task.odd', input, router)).toEqual({ ok: true, did: 'Give a task to someone' });
    vi.mocked(waitForTarget).mockRejectedValueOnce(new SyntaxError('bad selector'));
    expect(await runIn(actions, 'task.setOwner', input, 'tico', router)).toEqual({ ok: true, did: 'Gave #412 away' });
    expect(flight).not.toHaveBeenCalled();
  });

  it('refuses when can is false, without running', async () => {
    const r = await runIn(actions, 'task.setOwner', { task: 13, owner: 'agent:qa' }, 'tico', router);
    expect(r).toEqual({ ok: false, error: 'not_allowed' });
    expect(did).not.toHaveBeenCalled();
    expect(flight).not.toHaveBeenCalled();
  });

  it('refuses bad input with a readable error', async () => {
    expect(await runIn(actions, 'task.setOwner', { task: 4.5, owner: 'x' }, 'tico', router)).toEqual({
      ok: false,
      error: 'bad_input: task: expected a whole number',
    });
    expect(await runIn(actions, 'task.setOwner', { task: 4 }, 'search', router)).toEqual({
      ok: false,
      error: 'bad_input: owner: is required',
    });
    expect(await runIn(actions, 'task.setOwner', { task: 4, owner: 'x', who: 1 }, 'tico', router)).toEqual({
      ok: false,
      error: 'bad_input: who: is not a known field',
    });
    expect(did).not.toHaveBeenCalled();
  });

  it('refuses an action kept from Tico, from Tico only', async () => {
    const mine = defineAction({ ...setOwner, id: 'task.confirm', tico: false });
    const only = new Map<string, AnyAction>([[mine.id, mine as AnyAction]]);
    const input = { task: 412, owner: 'agent:qa' };
    expect(await runIn(only, 'task.confirm', input, 'tico', router)).toEqual({ ok: false, error: 'not_allowed' });
    expect(await showIn(only, 'task.confirm', input, router)).toEqual({ ok: false, error: 'not_allowed' });
    expect(did).not.toHaveBeenCalled();
    expect(await runIn(only, 'task.confirm', input, 'click', router)).toEqual({ ok: true, did: 'Gave #412 away' });
  });

  it("gives the action's output to the person's own press, never to Tico", async () => {
    did.mockReturnValue({ secret: 'shown-once' });
    const input = { task: 412, owner: 'agent:qa' };
    expect(await runIn(actions, 'task.setOwner', input, 'click', router)).toEqual({ ok: true, did: 'Gave #412 away', out: { secret: 'shown-once' } });
    const fromTico = await runIn(actions, 'task.setOwner', input, 'tico', router);
    expect(fromTico).toEqual({ ok: true, did: 'Gave #412 away' });
    expect('out' in fromTico).toBe(false);
    did.mockReset();
  });

  it('refuses an unknown action', async () => {
    expect(await runIn(actions, 'task.nope', {}, 'tico', router)).toEqual({ ok: false, error: 'unknown_action: task.nope' });
  });

  it('reports a refusal from the server', async () => {
    did.mockRejectedValueOnce(Object.assign(new Error('no'), { status: 403, code: 'forbidden' }));
    expect(await runIn(actions, 'task.setOwner', { task: 1, owner: 'x' }, 'click', router)).toEqual({ ok: false, error: 'not_allowed' });
    did.mockRejectedValueOnce(Object.assign(new Error('gone'), { status: 404, code: 'task_not_found' }));
    expect(await runIn(actions, 'task.setOwner', { task: 1, owner: 'x' }, 'click', router)).toEqual({ ok: false, error: 'task_not_found' });
  });

  it("carries the server's reason as one short sentence, the code unchanged", async () => {
    const input = { task: 1, owner: 'x' };
    did.mockRejectedValueOnce(new ApiError(422, 'skill_bundle', 'the skill has no SKILL.md at its root. Add one and send it again.'));
    expect(await runIn(actions, 'task.setOwner', input, 'click', router)).toEqual({ ok: false, error: 'skill_bundle', why: 'The skill has no SKILL.md at its root.' });
    did.mockRejectedValueOnce(new ApiError(403, 'forbidden', 'Only an owner or an admin approves a skill'));
    expect(await runIn(actions, 'task.setOwner', input, 'click', router)).toEqual({ ok: false, error: 'not_allowed', why: 'Only an owner or an admin approves a skill' });
    did.mockRejectedValueOnce(new ApiError(409, 'busy', `${'word '.repeat(60)}end`));
    const long = (await runIn(actions, 'task.setOwner', input, 'click', router)).why ?? '';
    expect(long.length).toBeLessThanOrEqual(140);
    expect(long.endsWith('…')).toBe(true);
  });

  it('never carries JSON, a stack, an address, a proxy page or a thrown error of our own', async () => {
    const input = { task: 1, owner: 'x' };
    for (const e of [
      new ApiError(422, 'validation', '{"loc":["body","name"],"msg":"field required"}'),
      new ApiError(500, 'internal', 'Traceback (most recent call last):\n  File "x"'),
      new ApiError(400, 'bad', 'TypeError: boom\n    at run (app.js:1:2)'),
      new ApiError(409, 'moved', 'It moved to https://example.test/secret?code=1'),
      new ApiError(502, 'http_502', 'Bad Gateway'),
      new ApiError(0, 'network', 'The server did not answer', true),
      Object.assign(new Error('no words'), { status: 409, code: 'conflict' }),
    ]) {
      did.mockRejectedValueOnce(e);
      expect(await runIn(actions, 'task.setOwner', input, 'click', router)).not.toHaveProperty('why');
    }
  });

  it('done from Tico shows only: no write, then the flight', async () => {
    const r = await showIn(actions, 'task.setOwner', { task: 412, owner: 'agent:qa' }, router);
    expect(r).toEqual({ ok: true, did: 'Gave #412 away' });
    expect(did).toHaveBeenCalledTimes(1);
    expect(did).toHaveBeenCalledWith('show');
    expect(waitForTarget).toHaveBeenCalledWith('task', 412, 1500, { show: true, label: 'Gave #412 away' });
    expect(flight).toHaveBeenCalledWith(dotEl, row, { kind: 'open', label: 'Gave #412 away' });
  });
});
