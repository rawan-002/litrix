// Phase 3.5, Slice 1 -- the reviewer-facing queue: ResearchPaper rows
// with AffiliationVerified IS NULL (REVIEWER_DIRECT entry point only --
// there is no attestation-review UI yet; that's deferred, see
// docs/deferred_until_gcp.md). Table + search + year/has-DOI filters + pagination,
// and a small decide dialog (Al-Baha / Not Al-Baha, mandatory reason)
// per row. On a successful decide, the row is removed from the list and
// the total is decremented -- no refetch needed. On error, the backend's
// own code/message is shown verbatim (affiliation-review-error.util.ts),
// never a silent failure.
import { Component, DestroyRef, computed, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { firstValueFrom } from 'rxjs';
import { AffiliationReviewApiService } from './affiliation-review-api.service';
import { QueuePaper } from './affiliation-review.models';
import { ApiErrorInfo, affiliationReviewApiError } from './affiliation-review-error.util';
import { WosEvidenceComponent } from '../../../shared/wos-evidence/wos-evidence.component';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

type YearFilter = '2024' | 'all';
type HasDoiFilter = '' | 'true' | 'false';

@Component({
  selector: 'app-affiliation-review-queue',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, WosEvidenceComponent, CommonModule],
  templateUrl: './queue-list.component.html',
})
export class QueueListComponent {
  private readonly api = inject(AffiliationReviewApiService);

  readonly pageSize = 25;

  readonly papers = signal<QueuePaper[]>([]);
  readonly total = signal(0);
  readonly offset = signal(0);
  readonly loading = signal(true);
  readonly loadFailed = signal(false);
  readonly loadError = signal<ApiErrorInfo | null>(null);

  readonly yearFilter = signal<YearFilter>('2024');
  readonly hasDoiFilter = signal<HasDoiFilter>('');

  /** What is typed in the search box; `query` is what the list shows now. */
  readonly searchText = signal('');
  readonly query = signal('');
  private yearBeforeSearch: YearFilter = '2024';
  private searchTimer?: ReturnType<typeof setTimeout>;
  /** Only the newest request may change the list. */
  private latestLoad = 0;

  readonly hasPrevPage = computed(() => this.offset() > 0);
  readonly hasNextPage = computed(() => this.offset() + this.papers().length < this.total());
  readonly rangeStart = computed(() => this.total() === 0 ? 0 : this.offset() + 1);
  readonly rangeEnd = computed(() => this.offset() + this.papers().length);

  // Decide dialog state -- a single dialog instance reused for every row
  // (never one per row), gated on `decidingPaper() !== null`.
  readonly decidingPaper = signal<QueuePaper | null>(null);
  readonly decidingValue = signal<boolean | null>(null); // true = Al-Baha, false = Not Al-Baha
  readonly decideReason = signal('');
  readonly deciding = signal(false);
  readonly decideError = signal<ApiErrorInfo | null>(null);

  readonly canConfirmDecide = computed(() =>
    !this.deciding() && this.decideReason().trim().length > 0
  );

  constructor() {
    inject(DestroyRef).onDestroy(() => clearTimeout(this.searchTimer));
    this.load();
  }

  async load(): Promise<void> {
    const load = ++this.latestLoad;
    this.loading.set(true);
    this.loadFailed.set(false);
    this.loadError.set(null);
    try {
      const yearMin = this.yearFilter() === 'all' ? null : 2024;
      const hasDoi = this.hasDoiFilter() === '' ? undefined : this.hasDoiFilter() === 'true';
      const res = await firstValueFrom(
        this.api.papers({ yearMin, hasDoi, q: this.query(), limit: this.pageSize, offset: this.offset() }),
      );
      if (load !== this.latestLoad) return;
      this.papers.set(res.papers);
      this.total.set(res.total);
    } catch (err) {
      if (load !== this.latestLoad) return;
      this.papers.set([]);
      this.total.set(0);
      this.loadFailed.set(true);
      this.loadError.set(affiliationReviewApiError(err));
    } finally {
      if (load === this.latestLoad) this.loading.set(false);
    }
  }

  onSearchInput(text: string): void {
    this.searchText.set(text);
    clearTimeout(this.searchTimer);
    this.searchTimer = setTimeout(() => this.applySearch(), 300);
  }

  clearSearch(): void {
    this.searchText.set('');
    this.applySearch();
  }

  private applySearch(): void {
    clearTimeout(this.searchTimer);
    const q = this.searchText().trim();
    if (q === this.query()) return;
    // A search covers every year; clearing it brings the earlier choice back.
    if (!this.query()) {
      this.yearBeforeSearch = this.yearFilter();
      this.yearFilter.set('all');
    } else if (!q) {
      this.yearFilter.set(this.yearBeforeSearch);
    }
    this.query.set(q);
    this.offset.set(0);
    this.load();
  }

  setYearFilter(v: YearFilter): void {
    if (this.loading() || this.yearFilter() === v) return;
    this.yearFilter.set(v);
    this.offset.set(0);
    this.load();
  }

  setHasDoiFilter(v: HasDoiFilter): void {
    if (this.loading() || this.hasDoiFilter() === v) return;
    this.hasDoiFilter.set(v);
    this.offset.set(0);
    this.load();
  }

  nextPage(): void {
    if (this.loading() || !this.hasNextPage()) return;
    this.offset.set(this.offset() + this.pageSize);
    this.load();
  }

  prevPage(): void {
    if (this.loading() || !this.hasPrevPage()) return;
    this.offset.set(Math.max(0, this.offset() - this.pageSize));
    this.load();
  }

  openDecide(paper: QueuePaper, decision: boolean): void {
    this.decidingPaper.set(paper);
    this.decidingValue.set(decision);
    this.decideReason.set('');
    this.decideError.set(null);
  }

  closeDecide(): void {
    if (this.deciding()) return; // never close out from under an in-flight request
    this.decidingPaper.set(null);
    this.decidingValue.set(null);
    this.decideReason.set('');
    this.decideError.set(null);
  }

  async confirmDecide(): Promise<void> {
    const paper = this.decidingPaper();
    const decision = this.decidingValue();
    const reason = this.decideReason().trim();
    if (!paper || decision === null || !reason) return;

    this.deciding.set(true);
    this.decideError.set(null);
    try {
      await firstValueFrom(this.api.decide(paper.paperId, { decision, reason }));
      // Success: remove the row and decrement the total -- no refetch.
      // A search may have replaced the list meanwhile; then the total is not ours to change.
      if (this.papers().some(p => p.paperId === paper.paperId)) {
        this.papers.update(ps => ps.filter(p => p.paperId !== paper.paperId));
        this.total.update(t => Math.max(0, t - 1));
      }
      this.decidingPaper.set(null);
      this.decidingValue.set(null);
      this.decideReason.set('');
    } catch (err) {
      // Deliberately keep the dialog OPEN on error -- the user's typed
      // reason stays, and the backend's own code/message is shown right
      // there, never a silent failure that just closes the dialog.
      this.decideError.set(affiliationReviewApiError(err));
    } finally {
      this.deciding.set(false);
    }
  }

  authorsText(p: QueuePaper): string {
    return p.authors.length ? p.authors.join(', ') : '—';
  }

  encodeURIComponent(s: string | null | undefined): string {
    return s ? window.encodeURIComponent(s) : '';
  }
}
