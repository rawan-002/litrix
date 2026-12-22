import { RANK_OPTIONS, rankLabel } from './rank-label';

describe('rankLabel', () => {
  it('maps Arabic spellings and old aliases to the English label', () => {
    expect(rankLabel('أستاذ')).toBe('Professor');
    expect(rankLabel(' أستاذ  مشارك ')).toBe('Associate Professor');
    expect(rankLabel('أستاذ مساعد')).toBe('Assistant Professor');
    expect(rankLabel('محاضر')).toBe('Lecturer');
    expect(rankLabel('معيد')).toBe('Teaching Assistant');
    expect(rankLabel('AssistantProfessor')).toBe('Assistant Professor');
    expect(rankLabel('demonstrator')).toBe('Teaching Assistant');
  });

  it('leaves every canonical option unchanged', () => {
    expect(RANK_OPTIONS.map(r => rankLabel(r))).toEqual(RANK_OPTIONS);
  });

  it('passes unknown values through and uses the fallback for blanks', () => {
    expect(rankLabel('Visiting Scholar')).toBe('Visiting Scholar');
    expect(rankLabel(null)).toBe('-');
    expect(rankLabel('  ', '')).toBe('');
  });
});
