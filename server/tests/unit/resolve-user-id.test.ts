/**
 * Unit tests: resolveUserId (F1 — trusted vs untrusted callers)
 *
 * Trusted callers (loopback / admin key) may supply user_id in tool inputs;
 * untrusted callers are ALWAYS bound to their own user_id (input ignored —
 * the IDOR boundary is unchanged).
 */
import { describe, it, expect } from 'vitest';
import { resolveUserId } from '../../src/mcp-server.js';
import { runWithCaller, type CallerIdentity } from '../../src/utils/caller-identity.js';
import { DEFAULT_USER_ID } from '../../src/services/memory/memory-scope-service.js';

describe('resolveUserId — trusted caller', () => {
  const trusted: CallerIdentity = { user_id: 'agent-a', trusted: true };

  it('honors a provided user_id', () => {
    expect(runWithCaller(trusted, () => resolveUserId('agent-f'))).toBe('agent-f');
  });

  it('falls back to the caller id when no input is provided', () => {
    expect(runWithCaller(trusted, () => resolveUserId(undefined))).toBe('agent-a');
    expect(runWithCaller(trusted, () => resolveUserId(''))).toBe('agent-a');
    expect(runWithCaller(trusted, () => resolveUserId('   '))).toBe('agent-a');
  });

  it('ignores non-string input', () => {
    expect(runWithCaller(trusted, () => resolveUserId(42))).toBe('agent-a');
    expect(runWithCaller(trusted, () => resolveUserId({ user_id: 'agent-e' }))).toBe('agent-a');
  });
});

describe('resolveUserId — untrusted caller', () => {
  const untrusted: CallerIdentity = { user_id: 'agent-f', trusted: false };

  it('ALWAYS returns the caller id, ignoring supplied input (IDOR boundary)', () => {
    expect(runWithCaller(untrusted, () => resolveUserId('agent-a'))).toBe('agent-f');
    expect(runWithCaller(untrusted, () => resolveUserId('agent-e'))).toBe('agent-f');
    expect(runWithCaller(untrusted, () => resolveUserId('agent-f'))).toBe('agent-f');
  });

  it('returns the caller id when no input is provided', () => {
    expect(runWithCaller(untrusted, () => resolveUserId(undefined))).toBe('agent-f');
    expect(runWithCaller(untrusted, () => resolveUserId(''))).toBe('agent-f');
  });
});

describe('resolveUserId — no caller context (safe default)', () => {
  it('falls back to DEFAULT_USER_ID and ignores the input', () => {
    expect(resolveUserId('someone-else')).toBe(DEFAULT_USER_ID);
    expect(resolveUserId(undefined)).toBe(DEFAULT_USER_ID);
  });
});
