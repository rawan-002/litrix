import { Component, computed, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { RouterLink } from '@angular/router';
import { firstValueFrom } from 'rxjs';
import { DuplicatePapersApiService } from './duplicate-papers-api.service';
import { ApprovalStatus, MergeApproval } from './duplicate-papers.models';
import { FriendlyApiError, friendlyApiError } from './duplicate-papers-error.util';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

@Component({
  selector: 'app-approvals-list',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, CommonModule, RouterLink],
  templateUrl: './approvals-list.component.html',
})
export class ApprovalsListComponent {
  private api = inject(DuplicatePapersApiService);

  // Unlike candidates(), the approvals endpoint's response has NO
  // count/limit/offset fields (re-confirmed against
  // duplicate_merge_views._list_approvals() -- {results: [...]} only), so
  // there is no real total to page against. "Next page" is therefore a
  // heuristic, not an exact bound: if a full page came back, there MIGHT
  // be more; a short page is the only reliable "no more" signal. This is
  // the standard, honest way to paginate without a server-side count --
  // never fabricate a count field that doesn't exist.
  readonly pageSize = 50;

  readonly approvals = signal<MergeApproval[]>([]);
  readonly offset = signal(0);
  readonly loading = signal(true);
  readonly loadFailed = signal(false);
  readonly loadError = signal<FriendlyApiError | null>(null); // see candidates-list.component.ts's identical note
  readonly statusFilter = signal<ApprovalStatus | 'ALL'>('PENDING');

  readonly statuses: (ApprovalStatus | 'ALL')[] =
    ['PENDING', 'APPROVED', 'REJECTED', 'REVOKED', 'EXECUTED', 'ALL'];

  readonly hasPrevPage = computed(() => this.offset() > 0);
  readonly hasNextPage = computed(() => this.approvals().length === this.pageSize);

  constructor() {
    this.load();
  }

  async load(): Promise<void> {
    this.loading.set(true);
    this.loadFailed.set(false);
    this.loadError.set(null);
    try {
      const res = await firstValueFrom(
        this.api.approvals({ status: this.statusFilter(), limit: this.pageSize, offset: this.offset() }),
      );
      this.approvals.set(res.results);
    } catch (err) {
      this.approvals.set([]);
      this.loadFailed.set(true);
      this.loadError.set(friendlyApiError(err));
    } finally {
      this.loading.set(false);
    }
  }

  // Changing the status filter always resets to the first page -- an
  // offset meaningful for one status's result set is not meaningful for
  // another's.
  setFilter(status: ApprovalStatus | 'ALL'): void {
    if (this.loading()) return;
    this.statusFilter.set(status);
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

  badgeClass(status: ApprovalStatus): string {
    switch (status) {
      case 'PENDING': return 'bg-amber-50 text-amber-700';
      case 'APPROVED': return 'bg-blue-50 text-blue-700';
      case 'REJECTED': return 'bg-red-50 text-red-700';
      case 'REVOKED': return 'bg-ink-100 text-ink-700';
      case 'EXECUTED': return 'bg-green-50 text-green-700';
    }
  }
}
