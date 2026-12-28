import { Component, computed, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { Router, RouterLink } from '@angular/router';
import { firstValueFrom } from 'rxjs';
import { DuplicatePapersApiService } from './duplicate-papers-api.service';
import { CandidateGroup } from './duplicate-papers.models';
import { keepReasonText, matchReasonText } from './duplicate-papers-text.util';
import { latexToText } from '../../../shared/utils/latex-text';
import { FriendlyApiError, friendlyApiError } from './duplicate-papers-error.util';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

@Component({
  selector: 'app-candidates-list',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, CommonModule, RouterLink],
  templateUrl: './candidates-list.component.html',
})
export class CandidatesListComponent {
  private api = inject(DuplicatePapersApiService);
  private router = inject(Router);

  readonly title = latexToText;
  readonly keepReason = keepReasonText;
  matchReasons(group: CandidateGroup): string {
    return [...new Set(group.match_reasons.map(matchReasonText))].join(' · ');
  }

  // The backend's own response shape is {count, limit, offset, results} --
  // a real total count exists for this endpoint (unlike approvals(), see
  // duplicate-papers-api.service.ts), so page bounds are computed exactly,
  // never guessed from the page length alone.
  readonly pageSize = 50;

  readonly groups = signal<CandidateGroup[]>([]);
  readonly totalCount = signal(0);
  readonly offset = signal(0);
  readonly loading = signal(true);
  readonly loadFailed = signal(false);
  // Additive alongside loadFailed -- loadFailed stays the plain boolean
  // existing callers/tests already key off; loadError carries the same
  // friendly-message/diagnostic-code split used on the detail screens,
  // for the template to show something more useful than a generic retry.
  readonly loadError = signal<FriendlyApiError | null>(null);
  readonly confidenceFilter = signal<'' | 'high' | 'review'>('');

  readonly hasPrevPage = computed(() => this.offset() > 0);
  readonly hasNextPage = computed(() => this.offset() + this.pageSize < this.totalCount());
  readonly pageLabel = computed(() => {
    const total = this.totalCount();
    if (total === 0) return '';
    const start = this.offset() + 1;
    const end = Math.min(this.offset() + this.pageSize, total);
    return `${start}-${end} of ${total}`;
  });

  constructor() {
    this.load();
  }

  async load(): Promise<void> {
    this.loading.set(true);
    this.loadFailed.set(false);
    this.loadError.set(null);
    try {
      const res = await firstValueFrom(
        this.api.candidates({
          confidence: this.confidenceFilter() || undefined,
          limit: this.pageSize,
          offset: this.offset(),
        }),
      );
      this.groups.set(res.results);
      this.totalCount.set(res.count);
    } catch (err) {
      this.groups.set([]);
      this.loadFailed.set(true);
      this.loadError.set(friendlyApiError(err));
    } finally {
      this.loading.set(false);
    }
  }

  // Active filters are preserved across pages (the filter value itself is
  // untouched by paging); changing the filter, conversely, always resets
  // back to the first page -- an old offset from a different, larger
  // result set must never be reused against a freshly-filtered one.
  setFilter(value: '' | 'high' | 'review'): void {
    if (this.loading()) return;
    this.confidenceFilter.set(value);
    this.offset.set(0);
    this.load();
  }

  nextPage(): void {
    if (this.loading() || !this.hasNextPage()) return; // no duplicate/out-of-range requests
    this.offset.set(this.offset() + this.pageSize);
    this.load();
  }

  prevPage(): void {
    if (this.loading() || !this.hasPrevPage()) return;
    this.offset.set(Math.max(0, this.offset() - this.pageSize));
    this.load();
  }

  reviewPair(survivorId: number, loserId: number): void {
    this.router.navigate(['/admin/duplicate-papers/plan', survivorId, loserId]);
  }
}
