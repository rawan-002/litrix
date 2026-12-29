// Full-page /search (replaced the old modal) so results have room and the
// ?q= URL is shareable. The permission gate lives on the backend - this page
// just renders what /api/search/ returns and labels the scope when the user
// is limited to system-authored papers.
import {
  Component, OnInit, OnDestroy, AfterViewInit,
  inject, signal, computed, effect, untracked, ViewChild, ElementRef,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { Router, ActivatedRoute } from '@angular/router';
import {
  Subject, debounceTime, distinctUntilChanged, map, switchMap, of, catchError,
} from 'rxjs';
import { LitrixApiService } from '../../services/litrix-api.service';
import { AffiliationService } from '../../core/services/affiliation.service';
import { researcherPrimaryName } from '../../shared/utils/researcher-name';
import {
  SearchProfileResult, SearchPaperResult, SearchTab,
} from '../../models/litrix.models';
import { PaperDetailModalComponent } from
  '../../components/paper-detail-modal/paper-detail-modal.component';
import { WosBadgeComponent } from '../../shared/wos-badge/wos-badge.component';
import { PageHeaderComponent } from '../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../shared/load-state/load-state.component';
import { QuartileBadgeComponent } from '../../shared/quartile-badge/quartile-badge.component';


@Component({
  selector: 'app-search',
  standalone: true,
  imports: [QuartileBadgeComponent, LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, WosBadgeComponent, CommonModule, FormsModule, PaperDetailModalComponent],
  templateUrl: './search.component.html',
})
export class SearchComponent implements OnInit, AfterViewInit, OnDestroy {
  @ViewChild('searchInput') searchInput?: ElementRef<HTMLInputElement>;

  private readonly api = inject(LitrixApiService);
  private readonly router = inject(Router);
  private readonly route = inject(ActivatedRoute);
  private readonly affiliation = inject(AffiliationService);
  readonly albahaOnly = this.affiliation.albahaOnly;

  readonly PAGE = 10;

  // Top-level result tabs. Publications = Journal + Conference, Books =
  // Book + Book Chapter, Researchers = profiles. Kept as one /api/search/
  // call (not three separate endpoints) - the backend's venue_type param
  // takes a comma list, so switching tabs just changes which types we ask
  // for; profiles come back regardless and are simply not shown outside the
  // Researchers tab.
  readonly tabs = [
    { key: 'publications' as const, label: 'Publications' },
    { key: 'books'        as const, label: 'Books' },
    { key: 'researchers'  as const, label: 'Researchers' },
  ];
  readonly activeTab = signal<SearchTab>('publications');

  // Sub-filter within the Publications tab.
  readonly pubTypes = [
    { key: 'all'        as const, label: 'All' },
    { key: 'Journal'    as const, label: 'Journal' },
    { key: 'Conference' as const, label: 'Conference' },
  ];
  readonly pubType = signal<'all' | 'Journal' | 'Conference'>('all');

  // Sub-filter within the Books tab.
  readonly bookTypes = [
    { key: 'all'         as const, label: 'All' },
    { key: 'Book'        as const, label: 'Book' },
    { key: 'BookChapter' as const, label: 'Book Chapter' },
  ];
  readonly bookType = signal<'all' | 'Book' | 'BookChapter'>('all');

  /** venue_type param actually sent to the API for the active tab. */
  private venueTypeParam(): string | undefined {
    if (this.activeTab() === 'books') {
      return this.bookType() === 'all' ? 'Book,BookChapter' : this.bookType();
    }
    if (this.activeTab() === 'publications') {
      return this.pubType() === 'all' ? 'Journal,Conference' : this.pubType();
    }
    return undefined;
  }

  setTab(t: SearchTab) {
    this.activeTab.set(t);
  }

  // Matches per tab. Empty when the server does not send them yet.
  readonly counts = signal<Partial<Record<SearchTab, number>>>({});
  /** The tab that papers() was loaded for. Another tab waits for its own answer. */
  readonly papersTab = signal<SearchTab | null>(null);
  readonly waiting = computed(() => this.activeTab() !== 'researchers' && !this.rangeReversed()
    && this.papersTab() !== this.activeTab());

  /** For an empty tab: where the results are. Its own tab too, when only its sub-filter is empty. */
  readonly elsewhere = computed(() => this.tabs
    .map(t => ({ ...t, count: this.counts()[t.key] ?? 0 }))
    .filter(t => t.count > 0));

  showResultsIn(t: SearchTab) {
    if (t === 'publications') this.pubType.set('all');
    if (t === 'books') this.bookType.set('all');
    this.activeTab.set(t);
  }

  private shownFor = '';

  /** A new text opens the first tab with results, unless the open tab has some. */
  private openTabWithResults(q: string) {
    if (q === this.shownFor) return;
    this.shownFor = q;
    const counts = this.counts();
    if (counts[this.activeTab()] !== 0) return;
    const first = this.tabs.find(t => counts[t.key]);
    if (first) this.showResultsIn(first.key);
  }
  setPubType(v: 'all' | 'Journal' | 'Conference') {
    this.pubType.set(v);
  }
  setBookType(v: 'all' | 'Book' | 'BookChapter') {
    this.bookType.set(v);
  }

  // Publication month range. A year without a chosen month means the whole year.
  readonly months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  readonly years = Array.from({ length: new Date().getFullYear() + 1 - 1990 + 1 },
                              (_, i) => new Date().getFullYear() + 1 - i);
  readonly rangeEnds = [
    { key: 'from', label: 'From', month: signal(1),  year: signal<number | null>(null) },
    { key: 'to',   label: 'To',   month: signal(12), year: signal<number | null>(null) },
  ];
  readonly monthRange = computed(() => {
    const [from, to] = this.rangeEnds.map(
      e => e.year() ? `${e.year()}-${String(e.month()).padStart(2, '0')}` : '');
    return { from, to };
  });
  readonly rangeReversed = computed(() => {
    const { from, to } = this.monthRange();
    return !!from && !!to && from > to;
  });
  readonly monthUnknown = signal(0);

  clearMonths() {
    const [from, to] = this.rangeEnds;
    from.year.set(null);
    from.month.set(1);
    to.year.set(null);
    to.month.set(12);
  }

  readonly query    = signal<string>('');
  readonly loading  = signal<boolean>(false);
  readonly loadingMore = signal<boolean>(false);
  readonly profiles = signal<SearchProfileResult[]>([]);
  /** The numbers on the shown cards are official Al-Baha papers. Follows the answer, not the toggle. */
  readonly officialCounts = signal(false);
  readonly papers   = signal<SearchPaperResult[]>([]);
  readonly papersHasMore = signal<boolean>(false);
  readonly paperLimit    = signal<number>(this.PAGE);
  readonly hasFullAccess = signal<boolean>(false);
  readonly hasSearched   = signal<boolean>(false);
  readonly error    = signal<string | null>(null);

  readonly selectedPaperId = signal<number | null>(null);

  private input$ = new Subject<string>();
  private attempt = 0;

  constructor() {
    // Header's Al-Baha toggle, the active tab, and each tab's own sub-filter
    // all re-run the current query through the same pipeline as typing does,
    // so results refresh live without retyping. Guarded to a real query
    // (empty at construction time, before ngOnInit even subscribes to
    // input$) so this never fires a spurious search.
    effect(() => {
      this.affiliation.albahaOnly();
      this.activeTab();
      this.pubType();
      this.bookType();
      this.monthRange();
      untracked(() => {
        const q = this.query().trim();
        if (q.length >= 2) this.input$.next(q);
      });
    });
  }

  ngOnInit() {
    // catchError lives inside switchMap so a backend error never kills the
    // outer stream - the input keeps working on the next keystroke.
    this.input$
      .pipe(
        debounceTime(250),
        // Skip only when nothing changed: a new tab, filter or month range must
        // search again for the same text.
        map(q => ({ q, key: JSON.stringify([this.attempt, q, this.albahaOnly(), this.venueTypeParam(), this.monthRange()]) })),
        distinctUntilChanged((a, b) => a.key === b.key),
        switchMap(({ q }) => {
          if (this.rangeReversed()) return of(null);
          if (q.length < 2) {
            this.profiles.set([]);
            this.papers.set([]);
            this.counts.set({});
            this.shownFor = '';
            this.hasSearched.set(false);
            this.monthUnknown.set(0);
            this.error.set(null);
            return of(null);
          }
          this.loading.set(true);
          this.hasSearched.set(true);
          this.error.set(null);
          // Every fresh query restarts paging from the first page.
          this.paperLimit.set(this.PAGE);
          const tab = this.activeTab(), official = this.albahaOnly();
          return this.api.search(q, this.PAGE, official, this.venueTypeParam(), this.monthRange()).pipe(
            map(res => ({ res, q, tab, official })),
            catchError(err => {
              this.error.set(
                err?.error?.error ||
                err?.message ||
                `Search failed (HTTP ${err?.status ?? '?'})`,
              );
              this.profiles.set([]);
              this.papers.set([]);
              this.counts.set({});
              this.papersTab.set(tab);
              return of(null);
            }),
          );
        }),
      )
      .subscribe(answer => {
        this.loading.set(false);
        if (!answer) return;
        const { res, q, tab, official } = answer;
        this.profiles.set(res.profiles ?? []);
        this.officialCounts.set(official);
        this.papers.set(res.papers ?? []);
        this.papersHasMore.set(!!res.papers_has_more);
        this.monthUnknown.set(res.month_unknown_count ?? 0);
        this.hasFullAccess.set(!!res.has_full_access);
        this.papersTab.set(tab);
        this.counts.set(res.counts ?? {});
        this.openTabWithResults(q);
      });

    // Hydrate from ?q= so refresh and shared links work.
    const initial = this.route.snapshot.queryParamMap.get('q') ?? '';
    if (initial) {
      this.query.set(initial);
      this.input$.next(initial.trim());
    }
  }

  /** "Try again" searches for the same text once more. */
  retry() {
    this.attempt++;
    this.input$.next(this.query().trim());
  }

  ngAfterViewInit() {
    queueMicrotask(() => this.searchInput?.nativeElement.focus());
  }

  ngOnDestroy() {
    this.input$.complete();
  }

  onInput(value: string) {
    this.query.set(value);
    this.input$.next(value.trim());
    // Mirror the query into the URL, replaceUrl so every keystroke doesn't
    // pile up in history.
    this.router.navigate([], {
      relativeTo: this.route,
      queryParams: value ? { q: value } : {},
      replaceUrl: true,
    });
  }

  clear() {
    this.query.set('');
    this.profiles.set([]);
    this.papers.set([]);
    this.papersHasMore.set(false);
    this.counts.set({});
    this.shownFor = '';
    this.monthUnknown.set(0);
    this.paperLimit.set(this.PAGE);
    this.hasSearched.set(false);
    this.router.navigate([], { relativeTo: this.route, queryParams: {}, replaceUrl: true });
    this.searchInput?.nativeElement.focus();
  }

  // Re-fetch the same query with a larger page size. The backend returns
  // results from the top, so we just replace the list with the bigger page.
  loadMorePapers() {
    const q = this.query().trim();
    if (q.length < 2 || this.loadingMore()) return;
    const next = this.paperLimit() + this.PAGE;
    this.paperLimit.set(next);
    this.loadingMore.set(true);
    this.api.search(q, next, this.albahaOnly(), this.venueTypeParam(), this.monthRange()).pipe(
      catchError(() => of(null)),
    ).subscribe(res => {
      this.loadingMore.set(false);
      if (!res) return;
      this.papers.set(res.papers ?? []);
      this.papersHasMore.set(!!res.papers_has_more);
    });
  }

  openProfile(p: SearchProfileResult) {
    this.router.navigate(['/profile', p.litrix_id]);
  }

  openPaper(p: SearchPaperResult) {
    this.selectedPaperId.set(p.paper_id);
  }

  closePaper() {
    this.selectedPaperId.set(null);
  }

  initials(p: SearchProfileResult): string {
    const src = researcherPrimaryName(p);
    return src.split(/\s+/).slice(0, 2)
      .map(s => s[0] || '').join('').toUpperCase() || '?';
  }

  primaryName(p: SearchProfileResult): string {
    return researcherPrimaryName(p, 'Unnamed');
  }
}
