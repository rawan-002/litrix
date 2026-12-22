// One English label per academic rank, for every page that shows one.
// Ranks are stored in English (backend/academic_rank.py
// CANONICAL_RANK_LABELS); the Arabic spellings and older aliases such as
// "AssistantProfessor" are mapped here as a safety net for rows that have
// not been normalized yet. Keep the key set in sync with that module.

export const RANK_OPTIONS = [
  'Professor',
  'Associate Professor',
  'Assistant Professor',
  'Lecturer',
  'Teaching Assistant',
];

// Keys are lower-cased with all whitespace removed.
const RANK_EN: Record<string, string> = {
  'أستاذ':              'Professor',
  'أستاذمشارك':         'Associate Professor',
  'أستاذمساعد':         'Assistant Professor',
  'محاضر':              'Lecturer',
  'معيد':               'Teaching Assistant',
  'professor':          'Professor',
  'associateprofessor': 'Associate Professor',
  'assistantprofessor': 'Assistant Professor',
  'lecturer':           'Lecturer',
  'teachingassistant':  'Teaching Assistant',
  'demonstrator':       'Teaching Assistant',
};

// Unknown values pass through unchanged rather than being hidden.
export function rankLabel(rank: string | null | undefined, fallback = '-'): string {
  const value = (rank || '').trim();
  if (!value) return fallback;
  return RANK_EN[value.toLowerCase().replace(/\s+/g, '')] ?? value;
}
