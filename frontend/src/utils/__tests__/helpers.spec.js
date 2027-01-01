import { describe, expect, it, vi } from 'vitest';
import { debounce, deepClone, formatDate, formatDuration, formatFileSize } from '../helpers';

describe('helpers', () => {
  it('formats duration', () => {
    expect(formatDuration(0)).toBe('0秒');
    expect(formatDuration(75)).toBe('1分15秒');
    expect(formatDuration(3661)).toBe('1小时1分1秒');
  });

  it('formats file size', () => {
    expect(formatFileSize(0)).toBe('0 B');
    expect(formatFileSize(1024)).toBe('1.00 KB');
    expect(formatFileSize(1024 * 1024)).toBe('1.00 MB');
  });

  it('formats date with the requested pattern', () => {
    expect(formatDate(new Date(2026, 0, 2, 3, 4, 5))).toBe('2026-01-02 03:04:05');
    expect(formatDate('')).toBe('');
  });

  it('deep clones nested structures', () => {
    const source = { a: 1, b: { c: [2, 3] } };
    const copy = deepClone(source);
    copy.b.c.push(4);
    expect(source.b.c).toEqual([2, 3]);
    expect(copy.b.c).toEqual([2, 3, 4]);
  });

  it('debounces calls', () => {
    vi.useFakeTimers();
    const fn = vi.fn();
    const debounced = debounce(fn, 100);
    debounced();
    debounced();
    vi.advanceTimersByTime(99);
    expect(fn).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(fn).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });
});
