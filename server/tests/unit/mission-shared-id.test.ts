/**
 * set_mission_shared_id — the authority matrix.
 *
 * Option C (operator-approved 2026-09-21): the mission OWNER or an OPERATOR may expand,
 * edit, or CLEAR a mission's `shared_id`. Both directions are permitted.
 *
 * WHY THE REFUSAL CASES LIVE HERE AND NOT IN THE LIVE TEST: the live end-to-end test was
 * run as the identity that owns the mission, so it could only ever exercise the permitted
 * paths. The refusal is the security-relevant half, and it could not be reached from that
 * identity at all. A permissions feature verified only on its allow path is not verified.
 *
 * The refusal bar is deliberately STRICTER than canViewMission, which returns true for ANY
 * team identity once a shared_id is set. Reusing it would let any identity that can merely
 * SEE a shared mission re-scope it — widening access for others or revoking it from
 * everyone. Read authority is not write authority.
 *
 * Part of the no-publish branch; nothing pushed.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';

process.env.REDIS_URL = 'redis://127.0.0.1:6399';
process.env.COGNITIVE_CONTROL_ENABLED = 'write';

vi.mock('../../src/database/connection.js', () => ({
  get_database: () => FAKE_DB,
  is_database_connected: () => true,
}));

import { FakeDb } from '../helpers/fake-mongo.js';
import { handleCognitiveTool } from '../../src/services/mission-cognition/mcp-tools.js';
import type { CallerIdentity } from '../../src/utils/caller-identity.js';

const FAKE_DB = new FakeDb();

const operator: CallerIdentity = { user_id: 'operator-human', trusted: true };
const owner: CallerIdentity = { user_id: 'owner-agent', trusted: false };
const stranger: CallerIdentity = { user_id: 'stranger-agent', trusted: false };

const txt = (r: Array<{ text: string }>) => r.map(x => x.text).join('\n');

afterEach(() => FAKE_DB.reset());

async function makeMission(): Promise<string> {
  const r = await handleCognitiveTool(
    'create_mission_v2',
    { title: 'shared-id scope test', intent: 'authority matrix', owner_id: 'owner-agent', success_criteria: ['c1'] },
    operator,
  );
  const m = /`(ms_[^`]+)`/.exec(txt(r));
  if (!m) throw new Error('could not parse mission id from: ' + txt(r).slice(0, 200));
  return m[1];
}

async function sharedOf(id: string): Promise<string | null> {
  const r = await handleCognitiveTool('get_mission_state', { mission_id: id }, operator);
  const j = /```json\n([\s\S]*?)\n```/.exec(txt(r));
  if (!j) throw new Error('could not parse mission state');
  return (JSON.parse(j[1]) as { shared_id?: string | null }).shared_id ?? null;
}

const set = (id: string, value: string | null, caller: CallerIdentity, reason = 'test') =>
  handleCognitiveTool('set_mission_shared_id', { mission_id: id, shared_id: value, reason }, caller);

describe('set_mission_shared_id — owner or operator, both directions', () => {
  it('the OWNER may set it, and it actually lands in mission state', async () => {
    const id = await makeMission();
    expect(await sharedOf(id)).toBeNull();
    const out = txt(await set(id, 'my-team', owner));
    expect(out).toContain('my-team');
    expect(out).toContain('owner');
    expect(await sharedOf(id)).toBe('my-team');
  });

  it('the OWNER may CLEAR it — narrowing is a first-class direction, not an afterthought', async () => {
    const id = await makeMission();
    await set(id, 'my-team', owner);
    expect(await sharedOf(id)).toBe('my-team');
    const out = txt(await set(id, null, owner));
    expect(out).toContain('unset');
    expect(await sharedOf(id)).toBeNull();
  });

  it('an OPERATOR may re-scope a mission they do not own', async () => {
    const id = await makeMission();
    const out = txt(await set(id, 'my-team', operator));
    expect(out).toContain('operator');
    expect(await sharedOf(id)).toBe('my-team');
  });

  it('REFUSES a non-owner, untrusted caller — and changes nothing', async () => {
    const id = await makeMission();
    const out = txt(await set(id, 'my-team', stranger));
    expect(out).toMatch(/requires the mission owner or a trusted caller/i);
    expect(await sharedOf(id)).toBeNull();          // no scope was granted
  });

  it('REFUSES a stranger even when the mission is ALREADY shared (the escalation case)', async () => {
    // This is the case canViewMission would wave through: once shared_id is set, ANY team
    // identity can VIEW the mission. Viewing must not confer the right to re-scope it.
    const id = await makeMission();
    await set(id, 'my-team', owner);
    const out = txt(await set(id, null, stranger));   // try to REVOKE access
    expect(out).toMatch(/requires the mission owner or a trusted caller/i);
    expect(await sharedOf(id)).toBe('my-team');       // access was NOT revoked
  });

  it('is a no-op when the value is unchanged, and says so', async () => {
    const id = await makeMission();
    await set(id, 'my-team', owner);
    const out = txt(await set(id, 'my-team', owner));
    expect(out).toContain('unchanged');
    expect(await sharedOf(id)).toBe('my-team');
  });

  it('requires a reason — an access change is not a content edit', async () => {
    const id = await makeMission();
    await expect(
      handleCognitiveTool('set_mission_shared_id', { mission_id: id, shared_id: 'my-team' } as never, owner),
    ).rejects.toThrow();
    expect(await sharedOf(id)).toBeNull();
  });
});
