import { yearRange } from './year-range';

describe('yearRange', () => {
  it('writes a range, one year, or the years when some are missing', () => {
    expect(yearRange([2026, 2025])).toBe('2025-2026');
    expect(yearRange([2026])).toBe('2026');
    expect(yearRange([2025, 2022])).toBe('2022, 2025');
    expect(yearRange([])).toBe('');
    expect(yearRange(undefined)).toBe('');
  });
});
