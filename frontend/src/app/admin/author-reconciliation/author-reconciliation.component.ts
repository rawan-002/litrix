import { Component, ElementRef, HostListener, computed, effect, inject, signal, viewChild } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { firstValueFrom } from 'rxjs';
import { environment } from '../../../environments/environment';
import { PageHeaderComponent } from '../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../shared/load-state/load-state.component';

/** One suggestion, or a link an admin removed by hand (then reviewId is null). */
export interface ReviewItem {
  reviewId: number | null;
  authorLinkId: number | null;
  paperId: number;
  paperTitle: string;
  doi: string | null;
  pubYear: number | null;
  scrapedName: string | null;
  scrapedAffiliation: string | null;
  hasAuthorList: boolean;
  suggestedUserId: number | null;
  suggestedName: string | null;
  suggestedDepartment: string | null;
  reason: string;
  excludedAsWrongAuthor: boolean;
  status: 'PENDING' | 'CONFIRMED' | 'REJECTED' | 'SKIPPED' | 'UNLINKED';
}

interface ReviewPage {
  items: ReviewItem[];
  nextCursor: string | null;
}

type Tab = 'PENDING' | 'REJECTED' | 'SKIPPED';
type Decision = 'CONFIRMED' | 'REJECTED' | 'SKIPPED';

interface DecisionResult {
  verification: 'will_verify' | 'needs_manual_review' | 'unchanged' | null;
  paperExcluded: boolean;
}

/** Fetch the next page on its own when decisions leave fewer items than this. */
const MIN_ITEMS = 5;

const ERRORS: Record<string, string> = {
  no_suggested_user: 'This suggestion has no member to link. Nothing was changed.',
  already_decided: 'This suggestion was already decided. Reload the page to see the current list.',
  not_found: 'This suggestion is no longer available. Reload the page to see the current list.',
  permission_denied: 'Only an administrator can review authors.',
};

/**
 * Author matches that were not strong enough to link automatically. The admin
 * sees what is printed on the paper beside the suggested member and decides.
 */
@Component({
  selector: 'app-author-reconciliation',
  standalone: true,
  imports: [PageHeaderComponent, LoadingComponent, EmptyComponent, LoadErrorComponent],
  templateUrl: './author-reconciliation.component.html',
})
export class AuthorReconciliationComponent {
  private readonly http = inject(HttpClient);
  private readonly base = `${environment.apiBaseUrl}/admin/author-review-queue`;
  private loadSeq = 0;
  /** Every item received in this tab, decided ones too, so none is shown twice. */
  private seen = new Set<string>();
  private readonly listEnd = viewChild<ElementRef<HTMLElement>>('listEnd');

  readonly tabs: { key: Tab; label: string }[] = [
    { key: 'PENDING', label: 'Pending' },
    { key: 'REJECTED', label: 'Rejected' },
    { key: 'SKIPPED', label: 'Skipped' },
  ];

  readonly tab = signal<Tab>('PENDING');
  readonly items = signal<ReviewItem[]>([]);
  readonly loading = signal(true);
  readonly nextCursor = signal<string | null>(null);
  readonly loadingMore = signal(false);
  readonly moreError = signal('');
  /** A further page was loaded and it was the last one. */
  readonly endReached = signal(false);
  readonly submitting = signal(false);
  readonly loadError = signal('');
  readonly error = signal('');
  readonly notice = signal('');

  /** Keyboard shortcuts act on the first pending item only. */
  readonly current = computed(() => (this.tab() === 'PENDING' ? this.items()[0] : undefined));

  constructor() {
    void this.load();

    // Load the next page shortly before the end of the list is on screen. A new
    // observer always reports once, so a page too short to push the end away is
    // followed by the next one. After a failure nothing is observed: only
    // "Try again" asks again.
    effect((onCleanup) => {
      const end = this.listEnd()?.nativeElement;
      if (!end || !this.nextCursor() || this.loadingMore() || this.moreError()) return;
      if (typeof IntersectionObserver === 'undefined') return;
      const observer = new IntersectionObserver((entries) => {
        if (entries.some((e) => e.isIntersecting)) void this.loadMore();
      }, { rootMargin: '0px 0px 400px 0px' });
      observer.observe(end);
      onCleanup(() => observer.disconnect());
    });
  }

  selectTab(tab: Tab): void {
    if (tab === this.tab() || this.submitting()) return;
    this.tab.set(tab);
    this.notice.set('');
    this.error.set('');
    void this.load();
  }

  async load(): Promise<void> {
    const seq = ++this.loadSeq;
    this.loading.set(true);
    this.loadError.set('');
    this.nextCursor.set(null);
    this.loadingMore.set(false);
    this.moreError.set('');
    this.endReached.set(false);
    try {
      const page = await this.fetchPage();
      if (seq !== this.loadSeq) return;
      this.seen.clear();
      this.items.set(this.unseen(page.items));
      this.nextCursor.set(page.nextCursor);
    } catch (err) {
      if (seq === this.loadSeq) {
        this.items.set([]);
        this.loadError.set(this.message(err, 'The list could not be loaded. Please try again.'));
      }
    } finally {
      if (seq === this.loadSeq) this.loading.set(false);
    }
  }

  async loadMore(): Promise<void> {
    const cursor = this.nextCursor();
    if (!cursor || this.loading() || this.loadingMore()) return;
    const seq = this.loadSeq;
    this.loadingMore.set(true);
    this.moreError.set('');
    try {
      const page = await this.fetchPage(cursor);
      if (seq !== this.loadSeq) return; // the tab changed meanwhile
      this.items.update((all) => [...all, ...this.unseen(page.items)]);
      this.nextCursor.set(page.nextCursor);
      this.endReached.set(!page.nextCursor);
    } catch (err) {
      if (seq === this.loadSeq) this.moreError.set(this.message(err, 'More papers could not be loaded.'));
    } finally {
      if (seq === this.loadSeq) this.loadingMore.set(false);
    }
    if (seq === this.loadSeq) this.fillUp();
  }

  /** Not after a failure: that waits for "Try again". */
  private fillUp(): void {
    if (this.items().length < MIN_ITEMS && !this.moreError()) void this.loadMore();
  }

  private fetchPage(cursor?: string): Promise<ReviewPage> {
    return firstValueFrom(this.http.get<ReviewPage>(`${this.base}/`, {
      params: { status: this.tab(), ...(cursor ? { cursor } : {}) },
    }));
  }

  itemKey(item: ReviewItem): string {
    return item.reviewId !== null ? `q-${item.reviewId}` : `u-${item.authorLinkId}`;
  }

  private unseen(items: ReviewItem[]): ReviewItem[] {
    return items.filter((i) => {
      const key = this.itemKey(i);
      return !this.seen.has(key) && this.seen.add(key);
    });
  }

  async decide(item: ReviewItem, decision: Decision): Promise<void> {
    if (this.submitting() || (decision === 'CONFIRMED' && !item.suggestedUserId)) return;
    this.submitting.set(true);
    this.error.set('');
    this.notice.set('');
    const url = item.reviewId === null
      ? `${this.base}/unlinked/${item.authorLinkId}/confirm/`
      : `${this.base}/${item.reviewId}/decide/`;
    try {
      const result = await firstValueFrom(this.http.post<DecisionResult>(url, { decision }));
      this.items.update((all) => all.filter((i) => i !== item));
      this.notice.set(this.outcome(item, decision, result));
      this.fillUp();
    } catch (err) {
      this.error.set(this.message(err, 'The decision was not saved. Please try again.'));
    } finally {
      this.submitting.set(false);
    }
  }

  // HostListener is removed together with the component.
  @HostListener('document:keydown', ['$event'])
  onKeydown(e: KeyboardEvent): void {
    if (e.ctrlKey || e.metaKey || e.altKey || e.repeat || this.loading()) return;
    const target = e.target as Element | null;
    if (target?.closest?.('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
    const item = this.current();
    const decision = ({ c: 'CONFIRMED', r: 'REJECTED', s: 'SKIPPED' } as Record<string, Decision>)[e.key?.toLowerCase()];
    if (item && decision) void this.decide(item, decision);
  }

  doiUrl(doi: string): string {
    return `https://doi.org/${encodeURI(doi)}`;
  }

  private outcome(item: ReviewItem, decision: Decision, result: DecisionResult): string {
    if (decision === 'SKIPPED') return 'Skipped. You can find it in the Skipped tab.';
    if (decision === 'REJECTED') {
      return result.paperExcluded
        ? 'Rejected. No member is linked to this paper, so it was excluded as wrong author.'
        : 'Rejected. The member was not linked.';
    }
    const linked = `${item.suggestedName ?? 'The member'} was linked.`;
    if (result.verification === 'will_verify') {
      return `${linked} The paper's affiliation will be checked in the next verification run.`;
    }
    if (result.verification === 'needs_manual_review') {
      return `${linked} The paper is still locked for another reason and needs a manual review in Affiliation Review.`;
    }
    return linked;
  }

  private message(err: unknown, fallback: string): string {
    const code = err instanceof HttpErrorResponse ? err.error?.error : undefined;
    return (typeof code === 'string' && ERRORS[code]) || fallback;
  }
}
