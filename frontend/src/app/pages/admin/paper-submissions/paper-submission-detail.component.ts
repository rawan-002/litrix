// Phase 3.3 -- reviewer-facing detail/decide page. Loads one submission
// by route param, renders the frozen metadataSnapshot (NOT existingPaper
// -- that preview came from check-doi at submission time and isn't
// re-fetched here) plus who submitted it and which author position/claim
// they picked. Approve is a single confirm (empty POST body); Reject uses
// the same small inline-reason-overlay pattern as affiliation-review's
// decide dialog (reason required, disabled while submitting).
import { Component, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { firstValueFrom } from 'rxjs';
import { PaperSubmissionApiService } from '../../../core/paper-submission/paper-submission-api.service';
import { SubmissionDetail } from '../../../core/paper-submission/paper-submission.models';
import { PaperSubmissionError, paperSubmissionApiError } from '../../../core/paper-submission/paper-submission-error.util';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

@Component({
  selector: 'app-paper-submission-detail',
  standalone: true,
  imports: [LoadErrorComponent, LoadingComponent, PageHeaderComponent, CommonModule, RouterLink],
  templateUrl: './paper-submission-detail.component.html',
})
export class PaperSubmissionDetailComponent {
  private readonly api = inject(PaperSubmissionApiService);
  private readonly route = inject(ActivatedRoute);

  readonly submission = signal<SubmissionDetail | null>(null);
  readonly loading = signal(true);
  readonly loadError = signal<PaperSubmissionError | null>(null);

  readonly approving = signal(false);
  readonly approveResult = signal<{ createdPaperId: number } | null>(null);
  readonly actionError = signal<PaperSubmissionError | null>(null);

  readonly rejecting = signal(false);
  readonly showRejectDialog = signal(false);
  readonly rejectReason = signal('');

  private submissionId = 0;

  constructor() {
    this.route.paramMap.subscribe((pm) => {
      const id = Number(pm.get('submissionId'));
      if (!Number.isFinite(id) || id <= 0) {
        this.loading.set(false);
        this.loadError.set({ code: null, message: 'Invalid submission id.', blocked: true });
        return;
      }
      this.submissionId = id;
      this.load();
    });
  }

  async load(): Promise<void> {
    this.loading.set(true);
    this.loadError.set(null);
    this.actionError.set(null);
    this.approveResult.set(null);
    try {
      const s = await firstValueFrom(this.api.getSubmission(this.submissionId));
      this.submission.set(s);
    } catch (err) {
      this.submission.set(null);
      this.loadError.set(paperSubmissionApiError(err));
    } finally {
      this.loading.set(false);
    }
  }

  async approve(): Promise<void> {
    if (this.approving()) return;
    this.approving.set(true);
    this.actionError.set(null);
    try {
      const res = await firstValueFrom(this.api.approveSubmission(this.submissionId));
      // load() resets approveResult to null at its start -- set it AFTER
      // reloading, or the success banner would flash and vanish immediately.
      await this.load();
      this.approveResult.set({ createdPaperId: res.createdPaperId });
    } catch (err) {
      this.actionError.set(paperSubmissionApiError(err));
    } finally {
      this.approving.set(false);
    }
  }

  openRejectDialog(): void {
    this.rejectReason.set('');
    this.actionError.set(null);
    this.showRejectDialog.set(true);
  }

  closeRejectDialog(): void {
    if (this.rejecting()) return;
    this.showRejectDialog.set(false);
    this.rejectReason.set('');
  }

  async confirmReject(): Promise<void> {
    const reason = this.rejectReason().trim();
    if (!reason || this.rejecting()) return;
    this.rejecting.set(true);
    this.actionError.set(null);
    try {
      await firstValueFrom(this.api.rejectSubmission(this.submissionId, reason));
      this.showRejectDialog.set(false);
      this.rejectReason.set('');
      await this.load();
    } catch (err) {
      this.actionError.set(paperSubmissionApiError(err));
    } finally {
      this.rejecting.set(false);
    }
  }

  canDecide(s: SubmissionDetail): boolean {
    return s.status === 'PENDING_REVIEW' || s.status === 'REVIEWER_UNASSIGNED';
  }

  statusLabel(status: SubmissionDetail['status']): string {
    switch (status) {
      case 'PENDING_REVIEW': return 'Pending review';
      case 'REVIEWER_UNASSIGNED': return 'Unassigned';
      case 'APPROVED': return 'Approved';
      case 'REJECTED': return 'Rejected';
    }
  }
}
