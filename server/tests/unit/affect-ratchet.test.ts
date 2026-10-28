/**
 * AFFECT-7 — the resting baseline is a setpoint, not a ratchet.
 *
 * The nightly consolidation used to set `baseline = the day's median band vector`, bounded only by
 * the band floor and ceiling. These tests pin the measured failure and the three properties that
 * fix it, so the trajectory cannot silently regress:
 *
 *  - the baseline stays inside the band around the CONSTANT, whatever the load;
 *  - the engine still reaches alarm afterwards, because a bounded baseline that also deadens the
 *    readout would be a worse bug than the one being fixed; and
 *  - a run of quiet days brings the setpoint back toward the constant, which is the difference
 *    between homeostasis and a bounded ratchet.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../../src/database/connection.js', () => ({
  get_database: () => null,
  is_database_connected: () => false,
  connect_to_mongodb: async () => {},
  close_connection: async () => {},
}));

import {
  AffectEngine,
  AFFECT_BASELINE,
  AFFECT_BASELINE_MAX_DRIFT,
  AFFECT_BANDS,
  stimulusFromToolCall,
} from '../../src/services/processing/affect-engine.js';

const engine = AffectEngine.get_instance();

beforeEach(() => {
  process.env.KATRA_AFFECT_ENABLED = '1';
  process.env.KATRA_AFFECT_IDENTITIES = 'test-identity';
});

afterEach(() => {
  delete process.env.KATRA_AFFECT_ENABLED;
});

/** One "day" of the load that broke it: a failure storm, then the nightly consolidation. */
async function heavyDay(identity: string, calls = 60): Promise<void> {
  for (let i = 0; i < calls; i += 1) {
    await engine.observe(identity, stimulusFromToolCall('brute-force-scan', false));
  }
  await engine.consolidate(identity);
}

describe('the resting baseline is bounded (AFFECT-7)', () => {
  it('never escapes the band around the constant, however many heavy days run', async () => {
    const identity = 'test-identity';
    // The pre-fix trajectory hit the 6.0 band ceiling on day 2 and was locked by day 3.
    for (let day = 0; day < 12; day += 1) await heavyDay(identity);
    const state = await engine.getState(identity);
    for (const band of AFFECT_BANDS) {
      const constant = AFFECT_BASELINE[band];
      const high = constant * (1 + AFFECT_BASELINE_MAX_DRIFT);
      const low = constant / (1 + AFFECT_BASELINE_MAX_DRIFT);
      expect(state.baseline[band]).toBeLessThanOrEqual(high + 1e-9);
      expect(state.baseline[band]).toBeGreaterThanOrEqual(low - 1e-9);
    }
  });

  it('leaves the engine ALIVE — alarm is still reachable after the load', async () => {
    const identity = 'test-identity';
    for (let day = 0; day < 12; day += 1) await heavyDay(identity);
    const before = await engine.getState(identity);
    await engine.observe(identity, stimulusFromToolCall('brute-force-scan', false));
    const after = await engine.getState(identity);
    // A bounded baseline that also flattened the readout would be the same defect wearing a fix.
    // The failure shock must still move the number, and it must still be able to reach the top third.
    expect(after.arousal).toBeGreaterThan(before.arousal);
    expect(after.arousal).toBeGreaterThan(0.6);
  });

  it('comes back toward the constant on quiet days — a setpoint, not a ratchet', async () => {
    const identity = 'test-identity';
    for (let day = 0; day < 8; day += 1) await heavyDay(identity);
    const loaded = await engine.getState(identity);
    const high = AFFECT_BASELINE.beta * (1 + AFFECT_BASELINE_MAX_DRIFT);
    expect(loaded.baseline.beta).toBeGreaterThan(AFFECT_BASELINE.beta + 0.05);

    // "Quiet" still means ONE benign call per cycle, and that call is still load — so the
    // equilibrium is above the constant, not at it. That is the honest shape of this: a day with
    // any work in it holds the setpoint above rest, and a day with none is not a day that produces
    // a trail at all. What must hold is that the restoring force is ACTIVE and the setpoint falls.
    const beta: number[] = [];
    for (let cycle = 0; cycle < 20; cycle += 1) {
      await engine.observe(identity, stimulusFromToolCall('get_health', true));
      await engine.consolidate(identity);
      if (cycle === 4 || cycle === 11) beta.push((await engine.getState(identity)).baseline.beta);
    }
    const [at5, at12] = beta;
    const recovered = await engine.getState(identity);

    expect(recovered.baseline.beta).toBeLessThan(loaded.baseline.beta);
    expect(at12).toBeLessThan(at5);          // still falling, not parked
    expect(recovered.baseline.beta).toBeLessThan(high);
  });

  it('reports baseline_moved honestly instead of always claiming movement', async () => {
    const identity = 'test-identity';
    await engine.observe(identity, stimulusFromToolCall('get_health', true));
    const first = await engine.consolidate(identity);
    expect(first.damped).toBe(true);
    // An empty trail means nothing to consolidate — and that must not look like a move either.
    const empty = await engine.consolidate(identity);
    expect(empty).toEqual({ damped: false, baseline_moved: false });
  });
});
