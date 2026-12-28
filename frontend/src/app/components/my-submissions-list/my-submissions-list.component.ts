// Researcher-facing "My submissions" strip on the own-profile view:
// status of every DOI submission the viewer has made. The list endpoint
// never includes a rejection reason (Submission.to_dict(include_snapshot=
// False) has no `decision` key at all -- only the detail endpoint does),
// so REJECTED rows lazily fetch their own detail, one request each, to
// show it -- acceptable since rejected rows are the minority case, not
// every row.
import { CommonModule } from '@angular/common';
import { Component, inject, signal } from '@angular/core';
import { firstValueFrom } from 'rxjs';
import { PaperSubmissionApiService } from '../../core/paper-submission/paper-submission-api.service';
import { SubmissionListItem } from '../../core/paper-submission/paper-submission.models';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../shared/load-state/load-state.component';

@Component({
  selector: 'app-my-submissions-list',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, CommonModule],
  templateUrl: './my-submissions-list.component.html',
})
export class MySubmissionsListComponent {
  private readonly api = inject(PaperSubmissionApiService);

  readonly loading = signal(true);
  readonly loadError = signal<string | null>(null);
  readonly submissions = signal<SubmissionListItem[]>([]);
  // submissionId -> fetched rejection reason (or '' while loading / not applicable).
  readonly rejectionReasons = signal<Map<number, string>>(new Map());

  constructor() {
    this.load();
  }

  async load(): Promise<void> {
    this.loading.set(true);
    this.loadError.set(null);
    try {
      const res = await firstValueFrom(this.api.listSubmissions({ role: 'researcher', limit: 50 }));
      this.submissions.set(res.results);
      this.loadRejectionReasons(res.results);
    } catch {
      this.loadError.set("Couldn't load your submissions. Please refresh the page.");
    } finally {
      this.loading.set(false);
    }
  }

  private loadRejectionReasons(items: SubmissionListItem[]): void {
    for (const item of items) {
      if (item.status !== 'REJECTED') continue;
      firstValueFrom(this.api.getSubmission(item.submissionId)).then((detail) => {
        if (!detail.decision?.reason) return;
        this.rejectionReasons.update((m) => {
          const next = new Map(m);
          next.set(item.submissionId, detail.decision!.reason!);
          return next;
        });
      }).catch(() => {
        // Best-effort only -- the row still shows "Rejected" without a
        // reason if this secondary fetch fails; never blocks the list.
      });
    }
  }

  statusLabel(status: SubmissionListItem['status']): string {
    switch (status) {
      case 'PENDING_REVIEW':
      case 'REVIEWER_UNASSIGNED':
        return 'Pending review';
      case 'APPROVED':
        return 'Approved';
      case 'REJECTED':
        return 'Rejected';
    }
  }
}
