export interface LatencyPoint {
  index: number;
  value: number;
}

export function splitLatencySeries<T>(
  samples: readonly T[],
  readValue: (sample: T) => number | null,
  readReachable: (sample: T) => boolean | number | null,
): LatencyPoint[][] {
  const segments: LatencyPoint[][] = [];
  let segment: LatencyPoint[] = [];

  samples.forEach((sample, index) => {
    const value = readValue(sample);
    const reachable = readReachable(sample);
    if (value === null || !Number.isFinite(value) || reachable === false || reachable === 0) {
      if (segment.length) segments.push(segment);
      segment = [];
      return;
    }
    segment.push({ index, value });
  });

  if (segment.length) segments.push(segment);
  return segments;
}
