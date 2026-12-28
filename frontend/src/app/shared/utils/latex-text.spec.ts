import { latexToText } from './latex-text';

describe('latexToText', () => {
  it('writes accents and special letters as normal letters', () => {
    const cases: [string, string][] = [
      ["Universit{\\'e} de Montr{\\'{e}}al", 'Université de Montréal'],
      ['M\\"uller and G{\\"o}del', 'Müller and Gödel'],
      ['Fran{\\c c}ois, Fran\\c{c}ois', 'François, François'],
      ["Garc{\\'\\i}a", 'García'],
      ['Stra{\\ss}e, {\\O}rsted, {\\L}\\\'{o}d\\\'z', 'Straße, Ørsted, Łódź'],
      ['Er\\H{o}s and \\v{S}koda', 'Erős and Škoda'],
      ['Security \\& {IoT}', 'Security & IoT'],
      ['A plain title: 100% unchanged', 'A plain title: 100% unchanged'],
      ['Decay of $\\alpha$ and $\\beta$', 'Decay of $\\alpha$ and $\\beta$'],
    ];
    for (const [latex, text] of cases) expect(latexToText(latex)).toBe(text);
    expect(latexToText(null)).toBe('');
  });
});
