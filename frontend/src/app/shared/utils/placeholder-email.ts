/** Members without an address have one made up by the import: pending.12@litrix.placeholder. */
export function realEmail(email: string | null | undefined): string {
  const e = (email || '').trim();
  return /@litrix\.placeholder$/i.test(e) ? '' : e;
}
