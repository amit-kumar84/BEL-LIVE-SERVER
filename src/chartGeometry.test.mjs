import assert from 'node:assert/strict';
import test from 'node:test';
import { splitLatencySeries } from './chartGeometry.ts';

const sample = (value, reachable, status = 'online') => ({
  gateway_latency_ms: value,
  latency_ms: value,
  gateway_reachable: reachable,
  target_reachable: reachable,
  status,
});

test('a missing RTT splits the series instead of bridging an outage', () => {
  const samples = [sample(5, true), sample(null, false, 'gateway_down'), sample(8, true)];

  assert.deepEqual(
    splitLatencySeries(samples, (item) => item.gateway_latency_ms, (item) => item.gateway_reachable),
    [[{ index: 0, value: 5 }], [{ index: 2, value: 8 }]],
  );
});

test('an unreachable endpoint breaks only its own RTT series', () => {
  const samples = [
    { ...sample(5, true), latency_ms: 7, target_reachable: true },
    { ...sample(6, false), latency_ms: 9, target_reachable: true },
    { ...sample(8, true), latency_ms: 10, target_reachable: true },
  ];

  const gateway = splitLatencySeries(samples, (item) => item.gateway_latency_ms, (item) => item.gateway_reachable);
  const target = splitLatencySeries(samples, (item) => item.latency_ms, (item) => item.target_reachable);

  assert.deepEqual(gateway.map((segment) => segment.map((point) => point.index)), [[0], [2]]);
  assert.deepEqual(target.map((segment) => segment.map((point) => point.index)), [[0, 1, 2]]);
});

test('non-finite RTT values are treated as missing samples', () => {
  const samples = [sample(5, true), sample(Number.NaN, true), sample(8, true)];

  assert.deepEqual(
    splitLatencySeries(samples, (item) => item.gateway_latency_ms, (item) => item.gateway_reachable),
    [[{ index: 0, value: 5 }], [{ index: 2, value: 8 }]],
  );
});
