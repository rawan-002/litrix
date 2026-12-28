import { conflictText, keepReasonText, matchReasonText, riskText, survivorReasonText } from './duplicate-papers-text.util';

describe('Plain words for the merge tools', () => {
  it('explains why papers match and why one is kept', () => {
    expect(['fuzzy_title_1.000', 'fuzzy_title_0.996', 'fuzzy_title_0.970', 'same_doi', 'new_code'].map(matchReasonText))
      .toEqual(['Titles are 100% alike', 'Titles are 99% alike', 'Titles are 97% alike', 'Same DOI', 'new_code']);
    expect(keepReasonText('has_doi')).toBe('Kept because it has a DOI');
    expect(survivorReasonText("winner has a populated DOI, loser does not -- choose_keep()'s priority-1 tiebreak"))
      .toBe('Kept because it has a DOI');
  });

  it('explains conflicts and losses, and shows an unknown text as it is', () => {
    expect(conflictText("pair_confidence='review' (not 'high')")).toContain('not alike enough');
    expect(conflictText('field PubYear: CONFLICT -- both populated, different values')).toBe('The two papers have a different value for PubYear');
    expect(conflictText('something new')).toBe('something new');
    expect(conflictText({ reason: 'x' })).toBe('{"reason":"x"}');
    expect(riskText("Abstract: loser has a value ('Some text') the winner lacks; an unmodified merge_group() run today would discard it"))
      .toBe("Only the paper to be removed has a value for Abstract: 'Some text'");
    expect(riskText('JournalID: loser has 77 the winner lacks; an unmodified merge_group() run today would discard it'))
      .toBe('Only the paper to be removed has a value for JournalID: 77');
  });
});
