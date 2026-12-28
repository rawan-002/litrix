// Phase 3.3 -- reviewer-facing queue. "Active" passes NO status param so
// the backend's own default applies (tenant-wide PENDING_REVIEW +
// REVIEWER_UNASSIGNED for an approve_paper_submissions holder, oldest
// first) -- a hardcoded status=PENDING_REVIEW here would silently hide
// every REVIEWER_UNASSIGNED row, which only a permission holder can ever
// act on. "History" passes status=APPROVED,REJECTED (newest first, same
// backend behavior when a status filter is given). No decide dialog here
// -- unlike affiliation-review's queue, decisions happen on the detail
// page (this feature's own spec), so each row is just a link.
//
// The list endpoint has no total-count field (confirmed: Submission.
// to_dict() + _list_submissions() return only `results`), so there is no
// prev/next-with-total pagination here -- a simple "Load more" bumps the
// limit and refetches, same pattern used when a backend has no count.
import { Component, computed, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { RouterLink } from '@angular/router';
import { firstValueFrom } from 'rxjs';
import { PaperSubmissionApiService } from '../../../core/paper-submission/paper-submission-api.service';
import { SubmissionListItem } from '../../../core/paper-submission/paper-submission.models';
import { PaperSubmissionError, paperSubmissionApiError } from '../../../core/paper-submission/paper-submission-error.util';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

type Tab = 'active' | 'history';

@Component({
  selector: 'app-paper-submissions-queue',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, CommonModule, RouterLink],
  templateUrl: './paper-submissions-queue.component.html',
})
export class PaperSubmissionsQueueComponent {
  private readonly api = inject(PaperSubmissionApiService);

  readonly LOAD_BATCH = 50;

  readonly tab = signal<Tab>('active');
  readonly limit = signal(this.LOAD_BATCH);
  readonly submissions = signal<SubmissionListItem[]>([]);
  readonly loading = signal(true);
  readonly loadError = signal<PaperSubmissionError | null>(null);

  // Heuristic "there might be more" -- true when the last fetch returned
  // exactly `limit` rows (no total count is available to know for sure).
  readonly hasMore = computed(() => this.submissions().length === this.limit());

  constructor() {
    this.load();
  }

  setTab(t: Tab): void {
    if (this.loading() || this.tab() === t) return;
    this.tab.set(t);
    this.limit.set(this.LOAD_BATCH);
    this.load();
  }

  loadMore(): void {
    if (this.loading() || !this.hasMore()) return;
    this.limit.update((n) => n + this.LOAD_BATCH);
    this.load();
  }

  async load(): Promise<void> {
    this.loading.set(true);
    this.loadError.set(null);
    try {
      const res = await firstValueFrom(this.api.listSubmissions({
        role: 'reviewer',
        status: this.tab() === 'history' ? ['APPROVED', 'REJECTED'] : undefined,
        limit: this.limit(),
      }));
      this.submissions.set(res.results);
    } catch (err) {
      this.submissions.set([]);
      this.loadError.set(paperSubmissionApiError(err));
    } finally {
      this.loading.set(false);
    }
  }

  statusLabel(status: SubmissionListItem['status']): string {
    switch (status) {
      case 'PENDING_REVIEW': return 'Pending review';
      case 'REVIEWER_UNASSIGNED': return 'Unassigned';
      case 'APPROVED': return 'Approved';
      case 'REJECTED': return 'Rejected';
    }
  }
}
