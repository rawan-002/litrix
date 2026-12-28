/** "2019-2026", "2026", or "2022, 2025" when years are missing in between. */
export function yearRange(years: readonly number[] | null | undefined): string {
  const sorted = [...new Set(years ?? [])].sort((a, b) => a - b);
  if (!sorted.length) return '';
  const first = sorted[0], last = sorted[sorted.length - 1];
  if (first === last) return String(first);
  return last - first === sorted.length - 1 ? `${first}-${last}` : sorted.join(', ');
}
