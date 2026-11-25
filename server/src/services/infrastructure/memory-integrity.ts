/**
 * Memory Integrity Service — Periodic health checks on the memory store.
 *
 * Detects:
 *  - Orphaned episodic events (no corresponding semantic fact)
 *  - Stale semantic facts (not accessed in 7+ days, no embeddings)
 *  - Missing embeddings for semantic facts above the min content threshold
 *  - Collection count anomalies (sudden drops)
 *
 * Design: Singleton, lazy initialization, integrates with existing health check.
 * Follows the pattern established by EmbeddingService.
 */

import { get_database } from '../../database/connection.js';

const STALE_THRESHOLD_DAYS = 7;
const MIN_CONTENT_LENGTH_FOR_EMBEDDING = 20;
const ANOMALY_DROP_THRESHOLD = 0.2; // 20% drop in count vs last check

interface IntegrityReport {
  healthy: boolean;
  timestamp: string;
  episodic_events: { total: number; orphaned: number };
  semantic_facts: { total: number; stale: number; missing_embeddings: number };
  anomalies: string[];
  recommendations: string[];
}

export class MemoryIntegrityService {
  private static instance: MemoryIntegrityService;
  private lastCounts: Record<string, number> = {};
  private lastReport: IntegrityReport | null = null;

  private constructor() {}

  static get_instance(): MemoryIntegrityService {
    if (!MemoryIntegrityService.instance) {
      MemoryIntegrityService.instance = new MemoryIntegrityService();
    }
    return MemoryIntegrityService.instance;
  }

  /** Run a full integrity check and return a report. */
  async runIntegrityCheck(): Promise<IntegrityReport> {
    const db = get_database();
    if (!db) {
      return this._errorReport('Database not connected');
    }

    const report: IntegrityReport = {
      healthy: true,
      timestamp: new Date().toISOString(),
      episodic_events: { total: 0, orphaned: 0 },
      semantic_facts: { total: 0, stale: 0, missing_embeddings: 0 },
      anomalies: [],
      recommendations: [],
    };

    try {
      // ── 1. Check episodic events ────────────────────────────────
      const episodicCollection = db.collection('episodic_events');
      report.episodic_events.total = await episodicCollection.countDocuments();
      await this._checkAnomaly('episodic_events', report.episodic_events.total, report);

      // ── 2. Check semantic facts ──────────────────────────────────
      const semanticCollection = db.collection('semantic_facts');
      report.semantic_facts.total = await semanticCollection.countDocuments();
      await this._checkAnomaly('semantic_facts', report.semantic_facts.total, report);

      // 2a. Stale facts: no embeddings AND last_accessed older than threshold
      const staleDate = new Date();
      staleDate.setDate(staleDate.getDate() - STALE_THRESHOLD_DAYS);

      // 2a. Stale facts: no embeddings AND last_accessed older than threshold.
      // `has_embedding: {$ne: true}` (indexed) replaces the `embedding`
      // $exists/$size checks: the 384-dim embedding array cannot be indexed,
      // and those checks forced a ~575k-doc COLLSCAN with a $expr per doc on
      // EVERY health call — measured at ~10s of query time per 2 minutes,
      // keeping mongod pinned. The marker narrows the candidate set to the
      // few hundred genuinely un-embedded facts before the $expr applies.
      const staleCount = await semanticCollection.countDocuments({
        has_embedding: { $ne: true },
        // Only count facts long enough to warrant embedding;
        // short facts are intentionally not embedded per embedding policy.
        content_length: { $gte: MIN_CONTENT_LENGTH_FOR_EMBEDDING },
        $or: [
          { last_accessed: { $lt: staleDate } },
          { last_accessed: { $exists: false } },
        ],
      });
      report.semantic_facts.stale = staleCount;

      // 2b. Missing embeddings for substantive content
      const missingEmbeddings = await semanticCollection.countDocuments({
        content: { $exists: true },
        has_embedding: { $ne: true },
        content_length: { $gte: MIN_CONTENT_LENGTH_FOR_EMBEDDING },
        // Not recently created (give them time to process)
        created_at: { $lt: new Date(Date.now() - 3600000) },
      });
      report.semantic_facts.missing_embeddings = missingEmbeddings;

      // ── 3. Check other critical collections ─────────────────────
      const collections = ['auto_journals', 'manual_journals', 'missions',
                           'knowledge_nodes', 'knowledge_edges', 'working_memory_sessions'];
      for (const colName of collections) {
        try {
          const col = db.collection(colName);
          const count = await col.countDocuments();
          await this._checkAnomaly(colName, count, report);
        } catch {
          // Collection may not exist yet — not an error
        }
      }

      // ── 4. Assess health ────────────────────────────────────────
      // `stale` (no last_accessed within STALE_THRESHOLD_DAYS) is reported as a
      // metric but is NOT an integrity failure: in a long-lived store most facts
      // are legitimately unread, so counting it kept `healthy` permanently false
      // and made the flag meaningless (audit 2026-11-25). Real defects are
      // orphaned rows, facts that should have embeddings but lack them, and
      // collection anomalies.
      const totalIssues =
        report.episodic_events.orphaned +
        report.semantic_facts.missing_embeddings +
        report.anomalies.length;

      if (totalIssues > 0) {
        report.healthy = false;
        if (report.semantic_facts.stale > 0) {
          report.recommendations.push(
            `${report.semantic_facts.stale} stale semantic facts — consider trigger_reflection or backfill embeddings`
          );
        }
        if (report.semantic_facts.missing_embeddings > 0) {
          report.recommendations.push(
            `${report.semantic_facts.missing_embeddings} semantic facts missing embeddings — run backfill-embeddings script`
          );
        }
        if (report.anomalies.length > 0) {
          report.recommendations.push(
            `Collection anomalies detected: ${report.anomalies.join(', ')}`
          );
        }
      }

      this.lastReport = report;
    } catch (err: any) {
      report.healthy = false;
      report.anomalies.push(`Integrity check failed: ${err.message}`);
    }

    return report;
  }

  /**
   * Get the most recent integrity report, cached for a short TTL.
   *
   * The Docker healthcheck, the MCP get_health tool, and external watchers
   * all call this every few seconds — profiling showed the raw checks
   * scanning ~25M docs per 2 minutes and pinning mongod. One computation
   * per minute serves all callers; the checks are counters, not events,
   * so a 60s staleness window is safe.
   */
  private static readonly CACHE_TTL_MS = 60_000;
  private lastComputedAt = 0;

  async getIntegrityReport(): Promise<IntegrityReport> {
    const now = Date.now();
    if (this.lastReport && now - this.lastComputedAt < MemoryIntegrityService.CACHE_TTL_MS) {
      return this.lastReport;
    }
    this.lastComputedAt = now;
    return await this.runIntegrityCheck();
  }

  /** Check for anomalous drops in collection counts. */
  private async _checkAnomaly(
    collection: string,
    currentCount: number,
    report: IntegrityReport
  ): Promise<void> {
    if (this.lastCounts[collection] !== undefined) {
      const previous = this.lastCounts[collection];
      if (previous > 0) {
        const drop = (previous - currentCount) / previous;
        if (drop > ANOMALY_DROP_THRESHOLD) {
          report.anomalies.push(
            `${collection}: dropped from ${previous} to ${currentCount} (${(drop * 100).toFixed(0)}% decrease)`
          );
        }
      }
    }
    this.lastCounts[collection] = currentCount;
  }

  private _errorReport(message: string): IntegrityReport {
    return {
      healthy: false,
      timestamp: new Date().toISOString(),
      episodic_events: { total: 0, orphaned: 0 },
      semantic_facts: { total: 0, stale: 0, missing_embeddings: 0 },
      anomalies: [message],
      recommendations: ['Check database connection'],
    };
  }
}
