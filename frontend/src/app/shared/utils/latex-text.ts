const ACCENTS: Record<string, string> = {
  '`': '\u0300', "'": '\u0301', '^': '\u0302', '~': '\u0303', '=': '\u0304', u: '\u0306', '.': '\u0307', '"': '\u0308',
  r: '\u030a', H: '\u030b', v: '\u030c', d: '\u0323', c: '\u0327', k: '\u0328', b: '\u0331',
};
const LETTERS: Record<string, string> = {
  ss: 'ß', ae: 'æ', AE: 'Æ', oe: 'œ', OE: 'Œ', aa: 'å', AA: 'Å', o: 'ø', O: 'Ø', l: 'ł', L: 'Ł', i: 'ı',
};

/** LaTeX accents as normal letters: "Universit{\'e}" becomes "Université". Formulas are left alone. */
export function latexToText(text: string | null | undefined): string {
  const accent = (_: string, mark: string, a?: string, b?: string) => ((a ?? b)! + ACCENTS[mark]).normalize('NFC');
  let s = (text || '')
    .replace(/\\([`'^~=."])\s*(?:\{\\?([A-Za-z])\}|\\?([A-Za-z]))/g, accent)
    .replace(/\\([urHvdckb])(?:\s*\{\\?([A-Za-z])\}|\s+([A-Za-z])(?![A-Za-z]))/g, accent)
    .replace(/\\(ss|ae|AE|oe|OE|aa|AA|o|O|l|L|i)(?![A-Za-z])(?:\{\}|\s+(?=[a-z]))?/g, (_, name) => LETTERS[name])
    .replace(/\\([&%$#_])/g, '$1');
  for (let before = ''; before !== s;) {
    before = s;
    s = s.replace(/\{([^{}]*)\}/g, '$1');
  }
  return s;
}
