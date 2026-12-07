// Departments page. Cards expand inline into a researcher list instead of
// navigating to a detail route - deans compare departments at a glance and
// inline expand keeps the context while jumping between cards.
import {
  Component, computed, inject, signal, effect, untracked,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { RouterLink } from '@angular/router';
import { LitrixApiService } from '../../services/litrix-api.service';
import { AffiliationService } from '../../core/services/affiliation.service';
import { researcherPrimaryName } from '../../shared/utils/researcher-name';


interface DeptCard {
  department_id: number;
  department_name: string;
  college_id: number | null;
  total_researchers: number;
  active_researchers: number;
  total_papers: number;
  total_citations: number;
  total_q1_papers: number;
  total_q2_papers: number;
  total_q3_papers: number;
  total_q4_papers: number;
  total_scopus_papers: number;
  total_isi_papers: number;
  journal_papers: number;
  conference_papers: number;
  avg_h_index: number;
  max_h_index: number;
}

interface ResearcherRow {
  user_id: number;
  litrix_id: string | null;
  full_name_ar: string | null;
  full_name_en: string | null;
  academic_rank: string | null;
  total_papers: number;
  total_citations: number;
  h_index: number;
  q1_papers: number;
}

type SortKey = 'total_papers' | 'total_citations' | 'avg_h_index' | 'total_researchers';


@Component({
  selector: 'app-departments',
  standalone: true,
  imports: [CommonModule, RouterLink],
  templateUrl: './departments.component.html',
})
export class DepartmentsComponent {
  private api = inject(LitrixApiService);
  private affiliation = inject(AffiliationService);

  readonly departments = signal<DeptCard[]>([]);
  readonly loading     = signal(true);
  readonly error       = signal<string | null>(null);

  readonly sortBy = signal<SortKey>('total_papers');
  readonly search = signal('');

  // Aliases the platform-wide switch (header toggle); the constructor effect
  // re-fetches the cards when it flips.
  readonly albahaOnly = this.affiliation.albahaOnly;

  readonly expandedId = signal<number | null>(null);
  readonly researchers = signal<ResearcherRow[]>([]);

  primaryName(r: ResearcherRow): string {
    return researcherPrimaryName(r, '-');
  }
  readonly resLoading = signal(false);

  // Distinct head-count, and the true university-wide papers/citations
  // (each paper counted once regardless of co-author count), from the
  // overview endpoint. Summing total_researchers/total_papers/total_citations
  // across the department cards double-counts anyone -- and any paper --
  // that spans two departments, so these back the header row instead.
  readonly overviewTotals = signal<{
    researchers: number | null;
    papers: number | null;
    citations: number | null;
  }>({ researchers: null, papers: null, citations: null });

  readonly sorted = computed(() => {
    const key = this.sortBy();
    const q   = this.search().toLowerCase().trim();
    let list = this.departments();
    if (q) {
      list = list.filter(d =>
        (d.department_name || '').toLowerCase().includes(q)
      );
    }
    return [...list].sort((a, b) => (b[key] ?? 0) - (a[key] ?? 0));
  });

  // Header-strip totals across all departments.
  readonly totals = computed(() => {
    const list = this.departments();
    const ov = this.overviewTotals();
    // The de-duped overview figures only help when several departments show;
    // a HoD sees one already-scoped card (and the overview endpoint itself
    // is scoped to that same one department for a HoD), so fall back to the
    // card's own numbers there.
    const useOverviewCount = list.length > 1;
    return {
      depts:       list.length,
      researchers: (useOverviewCount && ov.researchers != null)
                   ? ov.researchers
                   : list.reduce((s, d) => s + (d.total_researchers || 0), 0),
      papers:      (useOverviewCount && ov.papers != null)
                   ? ov.papers
                   : list.reduce((s, d) => s + (d.total_papers || 0), 0),
      citations:   (useOverviewCount && ov.citations != null)
                   ? ov.citations
                   : list.reduce((s, d) => s + (d.total_citations || 0), 0),
    };
  });

  constructor() {
    // The header's Al-Baha toggle re-fetches both the cards AND the
    // university-wide overview totals in lockstep (and collapses any open
    // department, whose numbers change with the filter) -- otherwise the
    // header row would freeze on whichever affiliation state was active at
    // component construction while the cards below kept moving. Runs once
    // on init too.
    effect(() => {
      const albahaOnly = this.affiliation.albahaOnly();
      untracked(() => {
        this.expandedId.set(null);
        this.refresh();
        this.api.getOverview(undefined, albahaOnly).subscribe({
          next: (r: any) => {
            const t = r?.totals || {};
            this.overviewTotals.set({
              researchers: typeof t.researchers === 'number' ? t.researchers : null,
              papers:      typeof t.papers === 'number' ? t.papers : null,
              citations:   typeof t.citations === 'number' ? t.citations : null,
            });
          },
          error: () => { /* fall back to the card sum */ },
        });
      });
    });
  }

  refresh() {
    // Keep the cards up while re-fetching (e.g. after toggling the filter) so
    // the page never blanks out.
    if (this.departments().length === 0) this.loading.set(true);
    this.api.listDepartments({
      ordering: '-total_papers', albahaOnly: this.albahaOnly(),
    }).subscribe({
      next: (r: any) => {
        // Response is either {results: [...]} when paginated or a bare array.
        const items = r?.results ?? r ?? [];
        this.departments.set(items);
        this.loading.set(false);
      },
      error: e => {
        if (this.departments().length === 0) {
          this.error.set(e?.error?.error || 'Failed to load departments');
        }
        this.loading.set(false);
      },
    });
  }

  toggleExpand(d: DeptCard) {
    if (this.expandedId() === d.department_id) {
      this.expandedId.set(null);
      return;
    }
    this.expandedId.set(d.department_id);
    this.resLoading.set(true);
    this.api.getDepartmentResearchers(d.department_id, this.albahaOnly()).subscribe({
      next: (r: any) => {
        const items = r?.results ?? r ?? [];
        this.researchers.set(items);
        this.resLoading.set(false);
      },
      error: () => {
        this.researchers.set([]);
        this.resLoading.set(false);
      },
    });
  }

  setSort(key: SortKey) {
    this.sortBy.set(key);
  }

  sortLabel(key: SortKey): string {
    return {
      total_papers:      'Papers',
      total_citations:   'Citations',
      avg_h_index:       'Avg h-index',
      total_researchers: 'Researchers',
    }[key];
  }

  // Ranks arrive both in Arabic (from the scrape) and English camelCase (from
  // the registration dropdown). Normalise both to one clean English label;
  // keys are space-stripped + lower-cased so both forms resolve, and unknown
  // values pass through unchanged rather than showing a dash.
  private static readonly RANK_EN: Record<string, string> = {
    'أستاذ':         'Professor',
    'أستاذمشارك':    'Associate Professor',
    'أستاذمساعد':    'Assistant Professor',
    'محاضر':         'Lecturer',
    'معيد':          'Teaching Assistant',
    'professor':           'Professor',
    'associateprofessor':  'Associate Professor',
    'assistantprofessor':  'Assistant Professor',
    'lecturer':            'Lecturer',
    'teachingassistant':   'Teaching Assistant',
    'demonstrator':        'Teaching Assistant',
  };

  rankLabel(rank: string | null | undefined): string {
    if (!rank) return '-';
    const key = rank.trim().toLowerCase().replace(/\s+/g, '');
    return DepartmentsComponent.RANK_EN[key] ?? rank.trim();
  }
}
