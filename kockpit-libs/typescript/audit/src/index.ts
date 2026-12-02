import { AsyncLocalStorage } from 'node:async_hooks';
import { randomUUID } from 'node:crypto';
import { hostname } from 'node:os';
import { gzipSync } from 'node:zlib';

export type AuditValue =
  | string
  | number
  | boolean
  | null
  | (AuditValue | undefined)[]
  | { [key: string]: AuditValue | undefined };
export type AuditEvent = Record<string, AuditValue | undefined>;
export interface AuditIndexedKeyValue {
  key: string;
  value: string;
  valueInteger?: number;
}
export interface AuditReport {
  id: string;
  domain: string;
  env: string;
  requestId: string;
  appId: string;
  hostname: string;
  version: string;
  artifact: string;
  /** Kockpit Instant: epoch seconds, NOT JavaScript milliseconds. */
  start: number;
  end: number;
  indexedKeyValues: AuditIndexedKeyValue[];
  audits: { type: string; events: AuditEvent[] }[];
}
export interface AuditRecord {
  id: string;
  /** Same partition key as the Java Kafka SDK: domain-env-appId. */
  key: string;
  value: Buffer;
}
interface QueuedAuditRecord {
  record: AuditRecord;
  runInContext: ReturnType<typeof AsyncLocalStorage.snapshot>;
}
interface EncodedAuditReport {
  json: Buffer;
  indexesDropped: boolean;
}
export interface AuditTransport {
  send(record: AuditRecord): Promise<void>;
  close?(): Promise<void>;
}
export interface AuditClientOptions {
  domain: string;
  env: string;
  appId: string;
  transport: AuditTransport;
  artifact?: string;
  /** Application build version, when available. */
  version?: string;
  hostname?: string;
  gzip?: boolean;
  maxQueueSize?: number;
  maxReportBytes?: number;
  maxEvents?: number;
  onDiagnostic?: (
    code:
      | 'queue_full'
      | 'client_closed'
      | 'report_rejected'
      | 'transport_failed'
      | 'invalid_request_id'
      | 'invalid_index'
      | 'index_budget_exceeded'
      | 'truncation_summary_omitted',
  ) => void;
}
export interface AuditStart {
  requestId?: string;
  indexed?: Record<string, string | undefined>;
  /** Optional original start, in epoch milliseconds, for an already completed operation. */
  startTimeMs?: number;
}

function epochSeconds(milliseconds: number): number {
  if (!Number.isFinite(milliseconds) || milliseconds < 0 || milliseconds > 8640000000000000)
    throw new Error('Invalid audit timestamp');
  return milliseconds / 1000;
}

function boundedInteger(value: number, min: number, max: number): number {
  if (!Number.isInteger(value) || value < min || value > max)
    throw new Error('Invalid audit limit');
  return value;
}
const TRACE_ID_INDEX = 'traceId';
const MAX_NON_TRACE_INDEXES = 31; // The report reserves one of its 32 indexes for traceId.
const TRUNCATED_EVENT_TYPE = 'sdk.truncated';

function isValidText(value: unknown, limit = 1024): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= limit;
}
function text(value: string, limit = 1024): string {
  if (!isValidText(value, limit)) throw new Error('Invalid audit text');
  return value;
}
function eventCopy(event: AuditEvent): AuditEvent {
  if (!event || typeof event !== 'object' || Array.isArray(event))
    throw new Error('Audit events must be JSON objects');
  let nodes = 0,
    bytes = 0;
  const visit = (value: AuditValue | undefined, depth: number): AuditValue => {
    if (++nodes > 4096 || depth > 10) throw new Error('Audit structure too large');
    if (typeof value === 'string') {
      if (value.length > 32768) throw new Error('Audit value too long');
      bytes += Buffer.byteLength(value);
    } else if (typeof value === 'number') {
      if (!Number.isFinite(value)) throw new Error('Invalid audit number');
    } else if (Array.isArray(value)) {
      if (value.length > 100) throw new Error('Too many audit array items');
      return Array.from({ length: value.length }, (_, i) => visit(value[i] ?? null, depth + 1));
    } else if (value && typeof value === 'object') {
      if (
        Object.getPrototypeOf(value) !== Object.prototype &&
        Object.getPrototypeOf(value) !== null
      )
        throw new Error('Audit objects must be plain JSON');
      const entries = Object.entries(value).filter(([, item]) => item !== undefined);
      if (entries.length > 32) throw new Error('Too many audit event fields');
      return Object.fromEntries(
        entries.map(([key, item]) => {
          text(key, 128);
          bytes += Buffer.byteLength(key);
          if (bytes > 131072) throw new Error('Audit event too large');
          return [key, visit(item, depth + 1)];
        }),
      );
    } else if (value !== null && typeof value !== 'boolean')
      throw new Error('Audit values must be JSON');
    if (bytes > 131072) throw new Error('Audit event too large');
    return value;
  };
  return visit(event, 0) as AuditEvent;
}

export class AuditSpan {
  private readonly groups = new Map<string, AuditEvent[]>();
  private readonly indexed = new Map<string, string>();
  private httpIndexes?: AuditIndexedKeyValue[];
  private count = 0;
  private bytes = 0;
  private truncated = 0;
  private readonly droppedByType = new Map<string, number>();
  private reservedEvents = 0;
  private reservedBytes = 0;
  private regularCount = 0;
  private regularBytes = 0;
  private finished = false;
  readonly id = randomUUID();
  private startedAt: number;
  get start() {
    return this.startedAt;
  }
  constructor(
    private readonly client: AuditClient,
    readonly requestId: string,
    private readonly maxEvents: number,
    private readonly maxBytes: number,
    startTimeMs = Date.now(),
  ) {
    this.startedAt = epochSeconds(startTimeMs);
  }
  /** Include an earlier correlated event before the report is finalized. */
  includeStart(startTimeMs: number): this {
    if (!this.finished) this.startedAt = Math.min(this.startedAt, epochSeconds(startTimeMs));
    return this;
  }
  /** Ignore invalid or excess indexes so audit metadata cannot interrupt the caller. */
  index(key: string, value: string | undefined): this {
    if (this.finished) return this;
    if (
      key === TRACE_ID_INDEX ||
      !isValidText(key, 128) ||
      !isValidText(value) ||
      (!this.indexed.has(key) && this.indexed.size >= MAX_NON_TRACE_INDEXES)
    ) {
      this.client.diagnostic('invalid_index');
      return this;
    }
    this.indexed.set(key, value);
    return this;
  }
  /** @internal Index the first incoming HTTP event recorded by the helper. */
  indexIncomingHttp(path: string, method: string, status: number): void {
    if (this.finished || this.httpIndexes) return;
    const indexes: AuditIndexedKeyValue[] = [];
    if (isValidText(path)) indexes.push({ key: 'requestUri', value: path });
    if (isValidText(method)) indexes.push({ key: 'httpMethod', value: method });
    if (Number.isInteger(status) && status >= -2147483648 && status <= 2147483647) {
      indexes.push({ key: 'httpStatus', value: String(status), valueInteger: status });
    }
    this.httpIndexes = indexes;
    if (indexes.length < 3) this.client.diagnostic('invalid_index');
  }
  private buildIndexes() {
    const httpIndexes = this.httpIndexes ?? [];
    const custom = Array.from(this.indexed, ([key, value]) => ({ key, value }))
      .filter(({ key }) => !httpIndexes.some((index) => index.key === key));
    const remaining = MAX_NON_TRACE_INDEXES - httpIndexes.length;
    return {
      indexedKeyValues: [
        ...httpIndexes,
        ...custom.slice(0, remaining),
        { key: TRACE_ID_INDEX, value: this.requestId },
      ],
      limitExceeded: custom.length > remaining,
    };
  }
  /** Reserve capacity before adding events; essential admission still obeys the total limits. */
  reserveEssential(events: number, bytes: number): this {
    if (this.finished || this.count) throw new Error('Reserve audit capacity before events');
    this.reservedEvents = Math.min(boundedInteger(events, 0, 10000), this.maxEvents);
    this.reservedBytes = Math.min(boundedInteger(bytes, 0, 1048576), this.maxBytes / 2);
    return this;
  }
  private drop(type: string): false {
    this.truncated++;
    const key = this.droppedByType.has(type) || this.droppedByType.size < 16 ? type : '_other';
    this.droppedByType.set(key, (this.droppedByType.get(key) ?? 0) + 1);
    return false;
  }
  event(type: string, event: AuditEvent): this {
    this.tryEvent(type, event);
    return this;
  }
  /** Returns false for invalid or oversized metadata without interrupting the caller. */
  tryEvent(type: string, event: AuditEvent, essential = false): boolean {
    return this.addEvent(type, event, essential, false);
  }
  /** Validate event metadata strictly, while retaining the usual capacity limits. */
  eventStrict(type: string, event: AuditEvent): this {
    this.addEvent(type, event, false, true);
    return this;
  }
  private addEvent(type: string, event: AuditEvent, essential: boolean, strict: boolean): boolean {
    if (this.finished) return false;
    let copy: AuditEvent;
    let size: number;
    try {
      text(type, 128);
      if (type === TRUNCATED_EVENT_TYPE) throw new Error('Reserved audit event type');
      if (
        this.count >= this.maxEvents ||
        (!essential && this.regularCount >= this.maxEvents - this.reservedEvents)
      )
        return this.drop(type);
      copy = eventCopy(event);
      size = Buffer.byteLength(JSON.stringify(copy)) + Buffer.byteLength(type) + 64;
    } catch (error) {
      if (strict) throw error;
      return this.drop('_invalid');
    }
    if (
      this.bytes + size > this.maxBytes / 2 ||
      (!essential && this.regularBytes + size > this.maxBytes / 2 - this.reservedBytes)
    )
      return this.drop(type);
    const events = this.groups.get(type) ?? [];
    events.push(copy);
    this.groups.set(type, events);
    this.bytes += size;
    this.count++;
    if (!essential) {
      this.regularCount++;
      this.regularBytes += size;
    }
    return true;
  }
  /** Idempotent. Queues a snapshot without awaiting the transport. */
  finish(endTimeMs = Date.now()): boolean {
    if (this.finished) return false;
    const end = Math.max(this.start, epochSeconds(endTimeMs));
    this.finished = true;
    if (this.truncated)
      this.groups.set(TRUNCATED_EVENT_TYPE, [
        { droppedEvents: this.truncated, droppedByType: Object.fromEntries(this.droppedByType) },
      ]);
    const { indexedKeyValues, limitExceeded } = this.buildIndexes();
    const accepted = this.client.submit({
      id: this.id,
      requestId: this.requestId,
      start: this.start,
      end,
      indexedKeyValues,
      audits: [...this.groups].map(([type, events]) => ({ type, events })),
    });
    if (limitExceeded) this.client.diagnostic('invalid_index');
    return accepted;
  }
}

/** Bounded, best-effort exporter. It never retries business operations. */
export class AuditClient {
  private readonly context = new AsyncLocalStorage<AuditSpan>();
  private readonly queue: QueuedAuditRecord[] = [];
  private readonly identity: Pick<
    AuditReport,
    'domain' | 'env' | 'appId' | 'hostname' | 'artifact' | 'version'
  >;
  private readonly maxQueueSize: number;
  private readonly maxReportBytes: number;
  private readonly maxEvents: number;
  private worker?: Promise<void>;
  private inFlight = false;
  private accepting = true;
  private closing?: Promise<void>;
  private counters = { accepted: 0, sent: 0, failed: 0, dropped: 0 };
  constructor(private readonly options: AuditClientOptions) {
    this.identity = {
      domain: text(options.domain, 128),
      env: text(options.env, 128),
      appId: text(options.appId, 128),
      hostname: text(options.hostname ?? hostname(), 256),
      artifact: text(options.artifact ?? options.appId, 256),
      version: options.version === undefined || options.version === '' ? '' : text(options.version),
    };
    this.maxQueueSize = boundedInteger(options.maxQueueSize ?? 100, 1, 10000);
    this.maxReportBytes = boundedInteger(options.maxReportBytes ?? 262144, 4096, 1048576);
    this.maxEvents = boundedInteger(options.maxEvents ?? 1000, 1, 10000);
  }
  start(input: AuditStart = {}): AuditSpan {
    const { requestId } = input;
    const validRequestId = isValidText(requestId);
    if (requestId !== undefined && !validRequestId) this.diagnostic('invalid_request_id');
    const span = new AuditSpan(
      this,
      validRequestId ? requestId : randomUUID(),
      this.maxEvents,
      this.maxReportBytes,
      input.startTimeMs,
    );
    for (const [key, value] of Object.entries(input.indexed ?? {})) span.index(key, value);
    return span;
  }
  current(): AuditSpan | undefined {
    return this.context.getStore();
  }
  withSpan<T>(span: AuditSpan, work: () => Promise<T>): Promise<T> {
    return this.context.run(span, work);
  }
  async run<T>(input: AuditStart, work: (span: AuditSpan) => Promise<T>): Promise<T> {
    const span = this.start(input);
    return this.context.run(span, async () => {
      try {
        return await work(span);
      } catch (error) {
        // No exception message/stack: these can contain credentials or provider data.
        span.event('sdk.execution', { outcome: 'error' });
        throw error;
      } finally {
        span.finish();
      }
    });
  }
  stats() {
    return { ...this.counters, pending: this.queue.length + (this.inFlight ? 1 : 0) };
  }
  /** @internal Report an audit issue without interrupting the caller. */
  diagnostic(code: Parameters<NonNullable<AuditClientOptions['onDiagnostic']>>[0]) {
    try {
      void Promise.resolve(this.options.onDiagnostic?.(code)).catch(() => {});
    } catch {
      /* Export diagnostics must not break callers. */
    }
  }
  /** Internal submission used by AuditSpan. */
  submit(report: Omit<AuditReport, keyof AuditClient['identity']>): boolean {
    if (!this.accepting || this.queue.length + (this.inFlight ? 1 : 0) >= this.maxQueueSize) {
      this.counters.dropped++;
      this.diagnostic(this.accepting ? 'queue_full' : 'client_closed');
      return false;
    }
    try {
      const { id, requestId, start, end, indexedKeyValues, audits } = report;
      const { json, indexesDropped, summaryOmitted } = this.encodeReport({
        ...this.identity,
        id,
        requestId,
        start,
        end,
        indexedKeyValues,
        audits,
      });
      const record: AuditRecord = {
        id,
        key: `${this.identity.domain}-${this.identity.env}-${this.identity.appId}`,
        value: this.options.gzip ? gzipSync(json) : json,
      };
      // Keep the submitter's application context without retaining the SDK span.
      const runInContext = this.context.exit(() => AsyncLocalStorage.snapshot());
      this.queue.push({ record, runInContext });
      this.counters.accepted++;
      this.schedule();
      if (indexesDropped) this.diagnostic('index_budget_exceeded');
      if (summaryOmitted) this.diagnostic('truncation_summary_omitted');
      return true;
    } catch {
      this.counters.dropped++;
      this.diagnostic('report_rejected');
      return false;
    }
  }
  private encodeReport(report: AuditReport): EncodedAuditReport & { summaryOmitted: boolean } {
    const json = Buffer.from(JSON.stringify(report));
    if (json.length <= this.maxReportBytes) {
      return { json, indexesDropped: false, summaryOmitted: false };
    }

    const summaryIndex = report.audits.findIndex(({ type }) => type === TRUNCATED_EVENT_TYPE);
    if (summaryIndex < 0) {
      const encoded = this.fitIndexes(report, json);
      if (encoded) return { ...encoded, summaryOmitted: false };
    } else {
      const audits = [...report.audits];
      const { droppedEvents } = audits[summaryIndex].events[0] ?? {};
      if (typeof droppedEvents === 'number') {
        audits[summaryIndex] = { type: TRUNCATED_EVENT_TYPE, events: [{ droppedEvents }] };
        const compact = this.fitIndexes({ ...report, audits });
        if (compact) return { ...compact, summaryOmitted: false };
      }
      audits.splice(summaryIndex, 1);
      const withoutSummary = this.fitIndexes({ ...report, audits });
      if (withoutSummary) return { ...withoutSummary, summaryOmitted: true };
    }
    throw new Error('Report too large');
  }
  private fitIndexes(
    report: AuditReport,
    json = Buffer.from(JSON.stringify(report)),
  ): EncodedAuditReport | undefined {
    if (json.length <= this.maxReportBytes) return { json, indexesDropped: false };

    const indexes = [...report.indexedKeyValues];
    let remainingBytes = json.length;
    // Keep the trace and earlier caller tags. Removing a tag also removes one comma
    // unless it was the only element of the JSON array.
    for (let i = indexes.length - 1; i >= 0 && remainingBytes > this.maxReportBytes; i--) {
      const tag = indexes[i];
      if (tag.key === TRACE_ID_INDEX) continue;
      remainingBytes -= Buffer.byteLength(JSON.stringify(tag)) + (indexes.length > 1 ? 1 : 0);
      indexes.splice(i, 1);
    }
    if (remainingBytes > this.maxReportBytes) return undefined;
    const trimmed = Buffer.from(JSON.stringify({ ...report, indexedKeyValues: indexes }));
    if (trimmed.length > this.maxReportBytes) return undefined;
    return { json: trimmed, indexesDropped: true };
  }
  private schedule() {
    if (this.worker) return;
    // The same worker can export reports submitted by different requests.
    this.worker = this.context.exit(() =>
      Promise.resolve()
        .then(() => this.drain())
        .finally(() => {
          this.worker = undefined;
          // Submission can happen between drain resolving and this finally callback.
          if (this.queue.length) this.schedule();
        }),
    );
  }
  private async drain() {
    let queued: QueuedAuditRecord | undefined;
    while ((queued = this.queue.shift())) {
      const { record, runInContext } = queued;
      this.inFlight = true;
      try {
        await runInContext(async () => {
          try {
            await this.options.transport.send(record);
            this.counters.sent++;
          } catch {
            this.counters.failed++;
            this.diagnostic('transport_failed');
          }
        });
      } finally {
        this.inFlight = false;
      }
    }
  }
  private async within(task: Promise<unknown>, timeoutMs: number): Promise<boolean> {
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      return await Promise.race([
        task.then(
          () => true,
          () => false,
        ),
        new Promise<boolean>((resolve) => {
          timer = setTimeout(() => resolve(false), timeoutMs);
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  }
  async flush(timeoutMs = 5000): Promise<boolean> {
    boundedInteger(timeoutMs, 1, 60000);
    return this.within(this.waitAll(), timeoutMs);
  }
  private async waitAll() {
    while (this.worker) await this.worker;
  }
  /** A timeout does not cancel an in-flight transport call; configure transport timeouts too. */
  async close(timeoutMs = 5000): Promise<boolean> {
    boundedInteger(timeoutMs, 1, 60000);
    this.accepting = false;
    this.closing ??= this.context.exit(async () => {
      await this.waitAll();
      await this.options.transport.close?.();
    });
    return this.within(this.closing, timeoutMs);
  }
}

export { recordIncomingHttp, recordOutgoingHttp, type FilteredHttpExchange } from './http';
