import { describe, expect, it, vi } from 'vitest';
import { gunzipSync } from 'node:zlib';
import { AsyncLocalStorage } from 'node:async_hooks';
import {
  AuditClient,
  recordIncomingHttp,
  recordOutgoingHttp,
  type AuditRecord,
  type AuditReport,
} from '../src';

function capture(options: Partial<ConstructorParameters<typeof AuditClient>[0]> = {}) {
  const records: AuditRecord[] = [];
  const client = new AuditClient({
    domain: 'pms',
    env: 'test',
    appId: 'studio',
    hostname: 'test-host',
    transport: {
      async send(record) {
        records.push(record);
      },
    },
    ...options,
  });
  return { client, records };
}
function decode(record: AuditRecord): AuditReport {
  return JSON.parse(
    (record.value[0] === 0x1f ? gunzipSync(record.value) : record.value).toString(),
  );
}

describe('Kockpit audit stream contract', () => {
  it('discards invalid tags at start and inside the business call', async () => {
    const onDiagnostic = vi.fn();
    const { client, records } = capture({ onDiagnostic });
    await expect(
      client.run(
        {
          requestId: 'original',
          indexed: { '': 'empty key', optional: undefined, user: '', kind: 'PREVIEW' },
        },
        async (span) => {
          span.index('oversized', 'x'.repeat(1025)).index('stage', 'READY');
          return 42;
        },
      ),
    ).resolves.toBe(42);
    expect(await client.flush()).toBe(true);
    expect(decode(records[0]).indexedKeyValues).toEqual([
      { key: 'kind', value: 'PREVIEW' },
      { key: 'stage', value: 'READY' },
      { key: 'traceId', value: 'original' },
    ]);
    expect(onDiagnostic.mock.calls).toEqual(Array.from({ length: 4 }, () => ['invalid_index']));
    await client.close();
  });
  it('keeps the trace ID when too many tags are supplied', async () => {
    const onDiagnostic = vi.fn();
    const { client, records } = capture({ onDiagnostic });
    const tags = Array.from({ length: 32 }, (_, i) => ({ key: `tag-${i}`, value: 'valid' }));
    const indexed = Object.fromEntries(tags.map(({ key, value }) => [key, value]));
    await expect(
      client.run({ requestId: 'original', indexed }, async () => 'done'),
    ).resolves.toBe('done');
    expect(await client.flush()).toBe(true);
    expect(decode(records[0]).indexedKeyValues).toEqual([
      ...tags.slice(0, 31),
      { key: 'traceId', value: 'original' },
    ]);
    expect(onDiagnostic.mock.calls).toEqual([['invalid_index']]);
    await client.close();
  });
  it('keeps the trace ID consistent across the report, index and incoming HTTP event', async () => {
    const onDiagnostic = vi.fn();
    const { client, records } = capture({ onDiagnostic });
    await client.run(
      {
        requestId: 'original',
        indexed: { traceId: 'initial-override', requestUri: '/manual', httpStatus: '418' },
      },
      async (span) => {
        span.index('traceId', 'later-override');
        span.index('httpMethod', 'MANUAL');
        expect(
          recordIncomingHttp(span, {
            startTimeMs: 1710500000000,
            endTimeMs: 1710500000035,
            method: 'PUT',
            path: '/orders',
            status: 201,
            requestBody: '{"item":"demo"}',
            responseBody: '{"created":true}',
          }),
        ).toBe(true);
      },
    );
    expect(await client.flush()).toBe(true);
    const report = decode(records[0]);
    expect(report.requestId).toBe('original');
    expect(report.indexedKeyValues).toEqual([
      { key: 'requestUri', value: '/orders' },
      { key: 'httpMethod', value: 'PUT' },
      { key: 'httpStatus', value: '201', valueInteger: 201 },
      { key: 'traceId', value: 'original' },
    ]);
    expect(report.audits).toEqual([
      {
        type: 'builtin.web',
        events: [
          {
            startTime: 1710500000000,
            endTime: 1710500000035,
            traceId: 'original',
            filtered: true,
            httpAuditedRequest: {
              method: 'PUT',
              uri: '/orders',
              params: {},
              body: '{"item":"demo"}',
            },
            httpAuditedResponse: { status: 201, body: '{"created":true}' },
          },
        ],
      },
    ]);
    expect(onDiagnostic.mock.calls).toEqual([['invalid_index'], ['invalid_index']]);
    await client.close();
  });
  it('gives incoming HTTP indexes priority over manual tags and the index count limit', async () => {
    const { client, records } = capture();
    const indexed = Object.fromEntries(Array.from({ length: 31 }, (_, i) => [`tag-${i}`, 'value']));
    const span = client.start({ requestId: 'http-priority', indexed });
    expect(recordIncomingHttp(span, {
      startTimeMs: 1710500000000,
      endTimeMs: 1710500000035,
      method: 'GET',
      path: '/first',
      status: 503,
    })).toBe(true);
    span.index('tag-0', 'updated');
    expect(span.finish()).toBe(true);
    expect(await client.flush()).toBe(true);
    const indexes = decode(records[0]).indexedKeyValues;
    expect(indexes).toHaveLength(32);
    expect(indexes.slice(0, 4)).toEqual([
      { key: 'requestUri', value: '/first' },
      { key: 'httpMethod', value: 'GET' },
      { key: 'httpStatus', value: '503', valueInteger: 503 },
      { key: 'tag-0', value: 'updated' },
    ]);
    expect(indexes.at(-1)).toEqual({ key: 'traceId', value: 'http-priority' });
    await client.close();
  });
  it('serializes an outgoing HTTP exchange with the consumer payload field', async () => {
    const { client, records } = capture();
    await client.run({}, async (span) => {
      expect(
        recordOutgoingHttp(span, {
          startTimeMs: 1710500000000,
          endTimeMs: 1710500000035,
          method: 'GET',
          path: '/inventory',
          status: 200,
          responseBody: '{"available":true}',
        }),
      ).toBe(true);
    });
    expect(await client.flush()).toBe(true);
    expect(decode(records[0]).indexedKeyValues.map(({ key }) => key)).toEqual(['traceId']);
    expect(decode(records[0]).audits).toEqual([
      {
        type: 'builtin.httpexchanges',
        events: [
          {
            startTime: 1710500000000,
            endTime: 1710500000035,
            filtered: true,
            httpAuditedRequest: { method: 'GET', uri: '/inventory', params: {}, body: null },
            httpAuditedResponse: { status: 200, payload: '{"available":true}' },
          },
        ],
      },
    ]);
    await client.close();
  });
  it('reserves the truncation event type for the SDK summary', async () => {
    const { client, records } = capture();
    const span = client.start();
    expect(span.tryEvent('sdk.truncated', { reason: 'application event' })).toBe(false);
    expect(() => span.eventStrict('sdk.truncated', {})).toThrow('Reserved audit event type');
    expect(span.tryEvent('pms', { state: 'READY' })).toBe(true);
    expect(span.finish()).toBe(true);
    expect(await client.flush()).toBe(true);
    expect(decode(records[0]).audits).toEqual([
      { type: 'pms', events: [{ state: 'READY' }] },
      { type: 'sdk.truncated', events: [{ droppedEvents: 1, droppedByType: { _invalid: 1 } }] },
    ]);
    await client.close();
  });
  it.each([
    { kind: 'empty', requestId: '' },
    { kind: 'oversized', requestId: 'x'.repeat(1025) },
  ])('replaces an $kind request ID without interrupting the business call', async ({ requestId }) => {
    let diagnostic: string | undefined;
    const { client, records } = capture({
      onDiagnostic: (code) => {
        diagnostic = code;
        throw new Error('callback');
      },
    });
    const work = vi.fn(async () => 42);
    await expect(client.run({ requestId }, work)).resolves.toBe(42);
    expect(work).toHaveBeenCalledOnce();
    expect(await client.flush()).toBe(true);
    const report = decode(records[0]);
    expect(report.requestId).toMatch(/^[a-f0-9-]{36}$/);
    expect(report.version).toBe('');
    expect(report.indexedKeyValues).toEqual([{ key: 'traceId', value: report.requestId }]);
    expect(diagnostic).toBe('invalid_request_id');
    await client.close();
  });
  it('omits undefined object fields without dropping the event', async () => {
    const { client, records } = capture();
    await client.run({}, async (span) => {
      const missing = Object.fromEntries(
        Array.from({ length: 32 }, (_, i) => [`missing-${i}`, undefined] as const),
      );
      expect(
        span.tryEvent('pms', {
          ...missing,
          status: 'READY',
          nested: { ok: true, reason: undefined },
          items: ['ready', undefined, { note: undefined }],
        }),
      ).toBe(true);
    });
    expect(await client.flush()).toBe(true);
    expect(decode(records[0]).audits).toEqual([
      { type: 'pms', events: [{ status: 'READY', nested: { ok: true }, items: ['ready', null, {}] }] },
    ]);
    await client.close();
  });
  it('drops invalid event metadata without changing the business result', async () => {
    const { client, records } = capture();
    await expect(
      client.run({}, async (span) => {
        span.event('bad', { date: new Date() } as never);
        expect(span.tryEvent('bad', { status: Number.NaN })).toBe(false);
        span.event('valid', { status: 'READY' });
        return 42;
      }),
    ).resolves.toBe(42);
    expect(await client.flush()).toBe(true);
    expect(decode(records[0]).audits).toEqual([
      { type: 'valid', events: [{ status: 'READY' }] },
      { type: 'sdk.truncated', events: [{ droppedEvents: 2, droppedByType: { _invalid: 2 } }] },
    ]);
    await client.close();
  });
  it('rejects invalid imported timestamps without finishing the span', async () => {
    const { client, records } = capture();
    expect(() => client.start({ startTimeMs: NaN })).toThrow('Invalid audit timestamp');
    const span = client.start({ startTimeMs: 1793984400000 });
    expect(() => span.finish(Infinity)).toThrow('Invalid audit timestamp');
    expect(span.finish(1793984400042)).toBe(true);
    await client.flush();
    expect(decode(records[0]).end).toBe(1793984400.042);
    await client.close();
  });
  it.each([false, true])(
    'serializes the consumer model with epoch seconds, grouped events and gzip=%s',
    async (gzip) => {
      const { client, records } = capture({ gzip, version: '1.8.2' });
      vi.useFakeTimers();
      try {
        vi.setSystemTime(new Date('2025-06-17T22:06:14.047Z'));
        const span = client.start({ requestId: 'preview-123', indexed: { kind: 'SOURCE_CODES' } });
        span.event('pms.execution', { status: 'PREVIEWING' });
        vi.setSystemTime(new Date('2025-06-17T22:06:18.958Z'));
        span.event('pms.execution', { status: 'READY' });
        expect(span.finish()).toBe(true);
        expect(span.finish()).toBe(false);
        await client.flush();
        expect(records).toHaveLength(1);
        expect(records[0].key).toBe('pms-test-studio');
        expect(decode(records[0])).toEqual({
          id: span.id,
          domain: 'pms',
          env: 'test',
          appId: 'studio',
          hostname: 'test-host',
          artifact: 'studio',
          version: '1.8.2',
          requestId: 'preview-123',
          start: Date.parse('2025-06-17T22:06:14.047Z') / 1000,
          end: Date.parse('2025-06-17T22:06:18.958Z') / 1000,
          indexedKeyValues: [
            { key: 'kind', value: 'SOURCE_CODES' },
            { key: 'traceId', value: 'preview-123' },
          ],
          audits: [
            { type: 'pms.execution', events: [{ status: 'PREVIEWING' }, { status: 'READY' }] },
          ],
        });
      } finally {
        vi.useRealTimers();
        await client.close();
      }
    },
  );
});

describe('Bounded asynchronous export', () => {
  it('exports each queued report in its own application context without an audit span', async () => {
    const applicationContext = new AsyncLocalStorage<string>();
    let enteredFirstSend!: () => void;
    let releaseFirstSend!: () => void;
    const firstStarted = new Promise<void>((resolve) => {
      enteredFirstSend = resolve;
    });
    const firstBlocked = new Promise<void>((resolve) => {
      releaseFirstSend = resolve;
    });
    const seen: Array<[string, string | undefined, string | undefined]> = [];
    const diagnosticContexts: Array<[string | undefined, string | undefined]> = [];
    const { client } = capture({
      transport: {
        async send(record) {
          const { requestId } = decode(record);
          seen.push([requestId, applicationContext.getStore(), client.current()?.requestId]);
          if (requestId === 'first') {
            enteredFirstSend();
            await firstBlocked;
          } else {
            throw new Error('test transport error');
          }
        },
      },
      onDiagnostic(code) {
        if (code === 'transport_failed') {
          diagnosticContexts.push([applicationContext.getStore(), client.current()?.requestId]);
        }
      },
    });

    await applicationContext.run('ctx-first', () => client.run({ requestId: 'first' }, async () => {
      expect(client.current()?.requestId).toBe('first');
    }));
    try {
      await firstStarted;
      await applicationContext.run('ctx-second', () => client.run({ requestId: 'second' }, async () => {
        expect(client.current()?.requestId).toBe('second');
      }));
    } finally {
      releaseFirstSend();
    }
    expect(await client.flush()).toBe(true);
    expect(seen).toEqual([['first', 'ctx-first', undefined], ['second', 'ctx-second', undefined]]);
    expect(diagnosticContexts).toEqual([['ctx-second', undefined]]);
    await client.close();
  });
  it('snapshots array items without preserving caller-provided serialization hooks', async () => {
    class CustomArray extends Array<string> {
      toJSON() {
        throw new Error('custom array serializer');
      }
    }
    const { client, records } = capture();
    await expect(
      client.run({}, async (span) => {
        expect(span.tryEvent('pms', { items: new CustomArray('first', 'second') })).toBe(true);
        return 42;
      }),
    ).resolves.toBe(42);
    expect(await client.flush()).toBe(true);
    expect(decode(records[0]).audits).toEqual([
      { type: 'pms', events: [{ items: ['first', 'second'] }] },
    ]);
    await client.close();
  });
  it('trims excess tag bytes while keeping events and the trace ID', async () => {
    const onDiagnostic = vi.fn();
    const { client, records } = capture({ maxReportBytes: 4096, onDiagnostic });
    const earlierTags = {
      a: 'x'.repeat(1000),
      b: 'é'.repeat(300) + '"'.repeat(200),
      c: 'x'.repeat(1000),
    };
    const span = client.start({
      requestId: 'trim-check',
      indexed: { ...earlierTags, d: 'x'.repeat(1000), e: 'x'.repeat(1000) },
    });
    expect(span.tryEvent('pms', { state: 'READY' }, true)).toBe(true);
    expect(span.finish()).toBe(true);
    expect(await client.flush()).toBe(true);
    expect(records[0].value.byteLength).toBeLessThanOrEqual(4096);
    expect(decode(records[0])).toMatchObject({
      requestId: 'trim-check',
      indexedKeyValues: [
        ...Object.entries(earlierTags).map(([key, value]) => ({ key, value })),
        { key: 'traceId', value: 'trim-check' },
      ],
      audits: [{ type: 'pms', events: [{ state: 'READY' }] }],
    });
    expect(onDiagnostic.mock.calls).toEqual([['index_budget_exceeded']]);
    await client.close();
  });
  it('shortens the truncation summary before it can discard accepted events', async () => {
    const onDiagnostic = vi.fn();
    const { client, records } = capture({ maxReportBytes: 4096, onDiagnostic });
    const span = client.start({ requestId: 'truncation-test', startTimeMs: 1750197974047 });
    const prefix = 'com.example.product.audit.' + 'Subsystem.Worker.Operation.'.repeat(5).slice(0, 98);
    const types = Array.from({ length: 26 }, (_, i) => prefix + String(i).padStart(3, '0'));
    for (const [i, type] of types.entries()) {
      expect(span.tryEvent(type, { ok: true })).toBe(i < 10);
    }
    expect(span.finish(1750197974084)).toBe(true);
    expect(await client.flush()).toBe(true);
    expect(records[0].value.byteLength).toBeLessThanOrEqual(4096);
    const report = decode(records[0]);
    expect(report.audits.slice(0, -1)).toEqual(
      types.slice(0, 10).map((type) => ({ type, events: [{ ok: true }] })),
    );
    expect(report.audits.at(-1)).toEqual({ type: 'sdk.truncated', events: [{ droppedEvents: 16 }] });
    expect(onDiagnostic).not.toHaveBeenCalled();
    await client.close();
  });
  it('keeps an exactly full required report when even the minimal truncation summary cannot fit', async () => {
    const onDiagnostic = vi.fn();
    const { client, records } = capture({ maxReportBytes: 4096, onDiagnostic });
    const baseReport = {
      id: 'report-id',
      requestId: 'request-id',
      start: 10,
      end: 11,
      indexedKeyValues: [{ key: 'traceId', value: 'request-id' }],
      audits: [{ type: 'pms', events: [{ payload: '' }] }],
    };
    expect(client.submit(baseReport)).toBe(true);
    expect(await client.flush()).toBe(true);
    const payload = 'x'.repeat(4096 - records[0].value.byteLength);
    expect(client.submit({
      ...baseReport,
      audits: [
        { type: 'pms', events: [{ payload }] },
        { type: 'sdk.truncated', events: [{ droppedEvents: 1 }] },
      ],
    })).toBe(true);
    expect(await client.flush()).toBe(true);
    expect(records[1].value.byteLength).toBe(4096);
    expect(decode(records[1]).audits).toEqual([{ type: 'pms', events: [{ payload }] }]);
    expect(onDiagnostic.mock.calls).toEqual([['truncation_summary_omitted']]);
    await client.close();
  });
  it('still rejects reports whose required data alone exceeds the byte limit', async () => {
    const onDiagnostic = vi.fn();
    const { client, records } = capture({ maxReportBytes: 4096, onDiagnostic });
    const span = client.start({ requestId: '"'.repeat(1024), indexed: { optional: 'tag' } });
    expect(span.finish()).toBe(false);
    expect(await client.flush()).toBe(true);
    expect(records).toHaveLength(0);
    expect(onDiagnostic.mock.calls).toEqual([['report_rejected']]);
    await client.close();
  });
  it('validates close timeouts before changing the client or transport state', async () => {
    const send = vi.fn(async () => {});
    const close = vi.fn(async () => {});
    const onDiagnostic = vi.fn();
    const { client } = capture({ transport: { send, close }, onDiagnostic });
    const running = client.start();
    await expect(client.close(0)).rejects.toThrow('Invalid audit limit');
    expect(close).not.toHaveBeenCalled();
    expect(running.finish()).toBe(true);
    expect(await client.close()).toBe(true);
    expect(close).toHaveBeenCalledOnce();
    expect(send).toHaveBeenCalledOnce();
    expect(client.start().finish()).toBe(false);
    expect(onDiagnostic.mock.calls).toEqual([['client_closed']]);
  });
  it('uses the client identity for both the partition key and the serialized report', async () => {
    const { client, records } = capture();
    const report: AuditReport = {
      id: 'report-id',
      domain: 'other-domain',
      env: 'other-env',
      appId: 'other-app',
      hostname: 'other-host',
      version: 'other-version',
      artifact: 'other-artifact',
      requestId: 'request-id',
      start: 10,
      end: 11,
      indexedKeyValues: [],
      audits: [],
    };
    expect(client.submit(report)).toBe(true);
    expect(await client.flush()).toBe(true);
    expect(records[0].key).toBe('pms-test-studio');
    expect(decode(records[0])).toEqual({
      ...report,
      domain: 'pms',
      env: 'test',
      appId: 'studio',
      hostname: 'test-host',
      version: '',
      artifact: 'studio',
    });
    await client.close();
  });
  it('snapshots nested HTTP data independently from later mutations', async () => {
    const { client, records } = capture();
    const event = {
      httpAuditedRequest: { method: 'GET', params: { limit: ['1'] } },
      httpAuditedResponse: { status: 200, payload: '{"settings":[]}' },
    };
    const span = client.start();
    span.event('builtin.httpexchanges', event);
    event.httpAuditedRequest.params.limit[0] = 'PRIVATE_MUTATION';
    span.finish();
    await client.flush();
    expect(decode(records[0]).audits[0].events[0]).toMatchObject({
      httpAuditedRequest: { params: { limit: ['1'] } },
    });
    expect(records[0].value.toString()).not.toContain('PRIVATE_MUTATION');
    await client.close();
  });
  it('rejects circular, overdeep, non-JSON and oversized nested data', async () => {
    const { client } = capture();
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    for (const bad of [
      circular,
      new Date(),
      { payload: 'x'.repeat(32769) },
      { items: Array(101).fill('x') },
      { value: Infinity },
    ])
      expect(() => client.start().eventStrict('bad', bad as never)).toThrow();
    let deep: unknown = 'leaf';
    for (let i = 0; i < 12; i++) deep = { child: deep };
    expect(() => client.start().eventStrict('bad', deep as never)).toThrow();
    await client.close();
  });
  it('isolates concurrent and nested contexts and preserves application results', async () => {
    const { client, records } = capture();
    await Promise.all(
      ['a', 'b'].map((requestId) =>
        client.run({ requestId }, async (span) => {
          await Promise.resolve();
          expect(client.current()).toBe(span);
          await client.run({ requestId: requestId + '-child' }, async (child) => {
            expect(client.current()).toBe(child);
            child.event('child', { owner: requestId });
          });
          expect(client.current()).toBe(span);
          span.event('parent', { owner: requestId });
          return 42;
        }),
      ),
    );
    expect(client.current()).toBeUndefined();
    await client.flush();
    const reports = records.map(decode);
    expect(reports).toHaveLength(4);
    for (const report of reports)
      expect(report.audits[0].events[0].owner).toBe(report.requestId[0]);
    await client.close();
  });
  it('preserves the same business exception and never exports its sensitive text', async () => {
    const { client, records } = capture();
    const failure = new Error('SECRET_PROVIDER_RESPONSE');
    await expect(
      client.run({}, async () => {
        throw failure;
      }),
    ).rejects.toBe(failure);
    await client.flush();
    expect(decode(records[0]).audits).toEqual([
      { type: 'sdk.execution', events: [{ outcome: 'error' }] },
    ]);
    expect(records[0].value.toString()).not.toContain('SECRET');
    await client.close();
  });
  it('bounds the queue including the in-flight report, reports overflow and bounds shutdown', async () => {
    let release!: () => void;
    const blocked = new Promise<void>((resolve) => {
      release = resolve;
    });
    const diagnostics: string[] = [];
    const send = vi.fn(() => blocked);
    const { client } = capture({
      transport: { send },
      maxQueueSize: 2,
      onDiagnostic: (code) => diagnostics.push(code),
    });
    expect(client.start().finish()).toBe(true);
    expect(client.start().finish()).toBe(true);
    await Promise.resolve();
    expect(client.start().finish()).toBe(false);
    expect(client.stats().pending).toBe(2);
    expect(await client.flush(10)).toBe(false);
    expect(await client.close(10)).toBe(false);
    expect(send).toHaveBeenCalledTimes(1);
    release();
    expect(await client.close()).toBe(true);
    expect(client.stats()).toEqual({ accepted: 2, sent: 2, failed: 0, dropped: 1, pending: 0 });
    expect(diagnostics).toEqual(['queue_full']);
    expect(client.start().finish()).toBe(false);
  });
  it('continues after transport failures and a throwing diagnostic callback', async () => {
    const send = vi.fn().mockRejectedValueOnce(new Error('SECRET')).mockResolvedValue(undefined);
    const { client } = capture({
      transport: { send },
      onDiagnostic: () => {
        throw new Error('callback');
      },
    });
    client.start().finish();
    client.start().finish();
    expect(await client.flush()).toBe(true);
    expect(client.stats()).toMatchObject({
      accepted: 2,
      sent: 1,
      failed: 1,
      dropped: 0,
      pending: 0,
    });
    await client.close();
  });
  it('snapshots events and bounds both the event count and total report size', async () => {
    const { client, records } = capture({ maxEvents: 2, maxReportBytes: 4096 });
    const span = client.start();
    const event = { status: 'READY' };
    span.event('pms', event);
    event.status = 'MUTATED';
    span.event('pms', { value: 'x'.repeat(2000) });
    span.event('pms', { status: 'FAILED' });
    span.event('pms', { status: 'OTHER' });
    span.finish();
    await client.flush();
    const report = decode(records[0]);
    expect(report.audits[0].events[0]).toEqual({ status: 'READY' });
    expect(report.audits.at(-1)?.type).toBe('sdk.truncated');
    expect(records[0].value.byteLength).toBeLessThanOrEqual(4096);
    expect(() => client.start().eventStrict('bad', { number: NaN })).toThrow();
    expect(
      () =>
        new AuditClient({
          domain: 'pms',
          env: 'test',
          appId: 'test',
          transport: { async send() {} },
          maxQueueSize: Infinity,
        }),
    ).toThrow();
    await client.close();
  });
});
