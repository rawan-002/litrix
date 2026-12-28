// Plain words for the codes of the merge tools (backend/tools/dedup_papers.py and
// merge_plan_generator.py). An unknown code is shown as it is, never hidden.

const MATCH: Record<string, string> = {
  same_doi: 'Same DOI',
  same_normalized_title: 'Same title, apart from spelling marks',
  same_lower_title: 'Same title',
  transitive: 'Both match another paper in this group',
};

export function matchReasonText(code: string): string {
  const score = /^fuzzy_title_([\d.]+)$/.exec(code)?.[1];
  // Rounded down: only identical titles are "100% alike".
  if (score) return `Titles are ${Math.floor(Number(score) * 100 + 1e-6)}% alike`;
  return MATCH[code] ?? code;
}

const KEEP: Record<string, string> = {
  has_doi: 'Kept because it has a DOI',
  citations: 'Kept because it has more citations',
  title_length: 'Kept because its title is more complete',
  is_verified: 'Kept because its record is verified',
  lowest_paper_id: 'Kept because it was added first',
  only_member: 'The only paper in this group',
};

export function keepReasonText(code: string): string {
  return KEEP[code] ?? code;
}

/** [start of the backend text, plain words]. The first match wins. */
type Phrases = [RegExp, string][];
const say = (phrases: Phrases, text: string): string => {
  const found = phrases.find(([pattern]) => pattern.test(text));
  return found ? text.replace(found[0], found[1]) : text;
};

const SURVIVOR: Phrases = [
  [/^winner has a populated DOI[^]*/, KEEP['has_doi']],
  [/^DOI presence tied; winner has more citations[^]*/, KEEP['citations']],
  [/^DOI presence and citations tied[^]*/, KEEP['title_length']],
  [/^DOI\/citations\/title-length tied[^]*/, KEEP['is_verified']],
  [/^all other tiebreaks tied[^]*/, KEEP['lowest_paper_id']],
  [/^single-member group[^]*/, KEEP['only_member']],
];
export const survivorReasonText = (text: string) => say(SURVIVOR, text);

const CLASSIFICATION: Record<string, string> = {
  SAFE_PLAN_CANDIDATE: 'No conflicts found',
  PLAN_REQUIRES_HUMAN_APPROVAL: 'Has conflicts',
  BLOCKED: 'Cannot be merged',
};
export const classificationText = (code: string) => CLASSIFICATION[code] ?? code;

const CONFLICTS: Phrases = [
  [/^one or both PaperIDs not found[^]*/, 'One of the two papers no longer exists'],
  [/^TenantID differs[^]*/, 'The two papers belong to different organisations'],
  [/^pair_confidence=[^]*/, 'The two papers are not alike enough to be sure they are the same'],
  [/^hard_exclusion_reason=different_doi_and_year_gap_gt_2[^]*/, 'The DOIs differ and the years are more than 2 apart'],
  [/^hard_exclusion_reason=different_doi_and_different_first_author[^]*/, 'The DOIs and the first authors differ'],
  [/^one side is a Corrigendum[^]*/, 'One of them is a correction or a retraction, which is a separate record'],
  [/^field (\w+): CONFLICT[^]*/, 'The two papers have a different value for $1'],
  [/^field (\w+): HUMAN_REVIEW[^]*/, 'Only the paper to be removed has a value for $1'],
  [/^dependency (\w+)\.\w+: [^]*/, 'Records linked to the paper need a decision first ($1)'],
  [/^doi_state: [^]*/, 'The DOIs need a decision'],
  [/^journal_state: [^]*/, 'The journals need a decision'],
  [/^author_content_conflicts: [^]*/, 'An author is written differently in the two papers'],
  [/^report_paper_decision_conflicts: [^]*/, 'The answers in the research reports differ'],
  [/^citations_cites_per_year_conflicts: [^]*/, 'The citations per year differ'],
];
export const conflictText = (item: unknown) =>
  typeof item === 'string' ? say(CONFLICTS, item) : JSON.stringify(item);

const RISKS: Phrases = [
  [/^Authors\.AuthorNameRaw \(UserID=\d+\): winner=(.+?), loser=(.+?) -- [^]*/, 'One spelling of an author name would be lost: kept $1, removed $2'],
  [/^(\w+)\.\w+: (\d+) loser row\(s\), [^]*/, 'Linked records of the removed paper that need a check: $2 ($1)'],
  [/^(\w+): loser has (?:a value \()?(.+?)\)? the winner lacks; [^]*/, 'Only the paper to be removed has a value for $1: $2'],
];
export const riskText = (text: string) => say(RISKS, text);
