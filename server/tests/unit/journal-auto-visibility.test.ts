/**
 * Regression: the store_journal → get_auto_journal round trip.
 *
 * The writer routes every non-manual source into `agent_journal_auto` and wrote
 * `source: 'system'` with only a `timestamp` field. The reader filtered
 * `source: 'auto'` and sorted on `created_at`. So an entry written through the
 * MCP tool was stored and then invisible through the only tool that reads that
 * collection — and would have sorted as null even if the filter had matched.
 * Only the Python heartbeat, which sets source:'auto', ever came back.
 *
 * Both halves are proved here against the real handlers and the in-memory
 * Mongo fake: the write lands with both timestamp fields, and the read sees it.
 */
import { describe, it, expect, vi } from 'vitest';

const holder = vi.hoisted(() => ({ db: null as any }));

vi.mock('../../src/database/connection.js', () => ({
  get_database: () => holder.db,
  is_database_connected: () => holder.db !== null,
  connect_to_mongodb: async () => {},
  close_connection: async () => {},
  get_client: () => null,
}));

import { FakeDb } from '../helpers/fake-mongo.js';
import { runWithCaller } from '../../src/utils/caller-identity.js';
import { handleStoreJournal, handleGetAutoJournal } from '../../src/mcp-server.js';

const CALLER = { user_id: 'agent-a', trusted: true } as any;

function textOf(result: any): string {
  expect(result).toHaveLength(1);
  expect(result[0].type).toBe('text');
  return result[0].text as string;
}

describe('journal: store_journal → get_auto_journal', () => {
  it('a system entry written by store_journal is visible to get_auto_journal', async () => {
    holder.db = new FakeDb();

    await runWithCaller(CALLER, () =>
      handleStoreJournal({
        user_id: 'agent-a',
        entry: 'the disk address repeated for nine days is an unpaid decision',
        source: 'system',
        tags: ['reflection'],
      }),
    );

    const text = textOf(await runWithCaller(CALLER, () => handleGetAutoJournal({ user_id: 'agent-a' })));

    expect(text).toContain('the disk address repeated for nine days');
    expect(text).toContain('Auto Journal (1)');
  });

  it('the stored document carries created_at as well as timestamp', async () => {
    holder.db = new FakeDb();

    await runWithCaller(CALLER, () =>
      handleStoreJournal({ user_id: 'agent-a', entry: 'x', source: 'system' }),
    );

    const doc = (await holder.db.collection('agent_journal_auto').findOne({})) as any;
    expect(doc.source).toBe('system');
    // created_at is what every reader sorts and filters on; the writer used to
    // omit it, so this is the contract the round trip depends on.
    expect(doc.created_at).toBeInstanceOf(Date);
    expect(doc.timestamp).toBeInstanceOf(Date);
  });

  it('entries from different sources in the same collection are all returned', async () => {
    holder.db = new FakeDb();

    // The heartbeat writer's row (source:'auto', created_at only).
    await holder.db.collection('agent_journal_auto').insertOne({
      user_id: 'agent-a',
      entry: 'heartbeat pulse',
      source: 'auto',
      created_at: new Date('2026-11-30T07:00:00Z'),
    });
    // The MCP writer's row.
    await runWithCaller(CALLER, () =>
      handleStoreJournal({ user_id: 'agent-a', entry: 'system reflection', source: 'system' }),
    );

    const text = textOf(await runWithCaller(CALLER, () => handleGetAutoJournal({ user_id: 'agent-a' })));

    expect(text).toContain('heartbeat pulse');
    expect(text).toContain('system reflection');
    expect(text).toContain('Auto Journal (2)');
  });
});
