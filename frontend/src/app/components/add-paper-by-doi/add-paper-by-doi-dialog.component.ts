// Researcher-facing "Add paper by DOI" flow: input -> checking (check-doi +
// metadata job, polling if still QUEUED/RUNNING) -> preview (author-position
// picker, NEW vs CLAIM) -> submitting -> success, or a terminal `blocked`
// state for an error that isn't fixed by retrying the same input. Pattern:
// an inline overlay dialog (same shape as affiliation-review's decide
// dialog) driven by a multi-step signal (same shape as
// manual-paper-entry.component.ts's form -> duplicateReview -> success).
//
// Self-contained: renders its own trigger button AND the dialog overlay,
// so a host page just drops in `<app-add-paper-by-doi-dialog
// (submitted)="..." />` with nothing else to wire up.
import { CommonModule } from '@angular/common';
import { Component, EventEmitter, Output, inject, signal, computed } from '@angular/core';
import { firstValueFrom } from 'rxjs';
import { PaperSubmissionApiService } from '../../core/paper-submission/paper-submission-api.service';
import { paperSubmissionApiError } from '../../core/paper-submission/paper-submission-error.util';
import {
  CheckDoiResponse, MetadataAuthor, MetadataJob, SubmissionStatus,
} from '../../core/paper-submission/paper-submission.models';

type Step = 'input' | 'checking' | 'preview' | 'submitting' | 'success' | 'blocked';

// There is no Retry-After/ETA anywhere in this API (confirmed by reading
// paper_metadata_job_queue.py/paper_metadata_service.py) -- a plain bounded
// poll is the only option, not a smart backoff.
const POLL_INTERVAL_MS = 1500;
const POLL_MAX_ATTEMPTS = 20;

// Sentinel distinguishing "nothing picked yet" (null; Confirm stays
// disabled) from an explicit, deliberate "I'm not in this author list"
// choice -- both are `null` on the wire but must not collapse into the
// same in-memory state here, or Confirm would never disable.
type AuthorSelection = { kind: 'order'; value: number } | { kind: 'claimedId'; value: number } | { kind: 'notListed' };

@Component({
  selector: 'app-add-paper-by-doi-dialog',
  standalone: true,
  imports: [CommonModule],
  templateUrl: './add-paper-by-doi-dialog.component.html',
})
export class AddPaperByDoiDialogComponent {
  private readonly api = inject(PaperSubmissionApiService);

  @Output() submitted = new EventEmitter<void>();

  readonly open = signal(false);
  readonly step = signal<Step>('input');
  readonly doiInput = signal('');
  readonly checkDoiResult = signal<CheckDoiResponse | null>(null);
  readonly metadataJob = signal<MetadataJob | null>(null);
  readonly selection = signal<AuthorSelection | null>(null);
  readonly errorMessage = signal<string | null>(null);
  readonly errorCode = signal<string | null>(null);
  readonly pollTimedOut = signal(false);
  readonly successStatus = signal<SubmissionStatus | null>(null);

  readonly busy = computed(() => this.step() === 'checking' || this.step() === 'submitting');
  readonly isClaim = computed(() => this.checkDoiResult()?.existingPaper != null);
  readonly metadataAuthors = computed<MetadataAuthor[]>(() => this.metadataJob()?.result?.authors ?? []);
  readonly pickableClaimAuthors = computed(() =>
    (this.checkDoiResult()?.existingPaper?.authors ?? []).filter((a) => !a.hasUser),
  );
  readonly canSubmit = computed(() => this.selection() !== null);

  openDialog(): void {
    this.open.set(true);
    this.step.set('input');
    this.doiInput.set('');
    this.checkDoiResult.set(null);
    this.metadataJob.set(null);
    this.selection.set(null);
    this.errorMessage.set(null);
    this.errorCode.set(null);
    this.pollTimedOut.set(false);
    this.successStatus.set(null);
  }

  closeDialog(): void {
    if (this.busy()) return;
    this.open.set(false);
  }

  async submitDoi(): Promise<void> {
    if (this.busy()) return;
    const doi = this.doiInput().trim();
    if (!doi) return;

    this.errorMessage.set(null);
    this.errorCode.set(null);
    this.pollTimedOut.set(false);
    this.step.set('checking');

    try {
      const checkResult = await firstValueFrom(this.api.checkDoi(doi));
      this.checkDoiResult.set(checkResult);

      const job = await firstValueFrom(this.api.createMetadataJob(doi));
      const resolvedJob = await this.resolveJob(job);
      if (resolvedJob === null) {
        // Timed out polling -- pollTimedOut is already set; stay on
        // 'checking' so the template can offer Retry without losing the
        // checkDoiResult already fetched.
        return;
      }
      if (resolvedJob.status === 'FAILED') {
        this.errorMessage.set(
          resolvedJob.errorCode === 'NOT_FOUND'
            ? "We couldn't find this paper's details automatically. Please check the DOI."
            : (resolvedJob.errorMessage || 'Fetching this paper’s details failed. Please try again.'),
        );
        this.errorCode.set(resolvedJob.errorCode);
        this.step.set('input');
        return;
      }

      this.metadataJob.set(resolvedJob);
      this.selection.set(
        !this.isClaim() && resolvedJob.suggestedAuthorOrder != null
          ? { kind: 'order', value: resolvedJob.suggestedAuthorOrder }
          : null,
      );
      this.step.set('preview');
    } catch (err) {
      const { message, code } = paperSubmissionApiError(err);
      this.errorMessage.set(message);
      this.errorCode.set(code);
      this.step.set('input');
    }
  }

  // Polls getMetadataJob while QUEUED/RUNNING, up to POLL_MAX_ATTEMPTS.
  // Returns the terminal job, or null if the poll budget ran out first
  // (pollTimedOut is set in that case).
  private async resolveJob(job: MetadataJob): Promise<MetadataJob | null> {
    let current = job;
    let attempts = 0;
    while (current.status === 'QUEUED' || current.status === 'RUNNING') {
      if (attempts >= POLL_MAX_ATTEMPTS) {
        this.pollTimedOut.set(true);
        return null;
      }
      await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS));
      current = await firstValueFrom(this.api.getMetadataJob(current.jobId));
      attempts++;
    }
    return current;
  }

  retryAfterTimeout(): void {
    this.pollTimedOut.set(false);
    this.step.set('input');
  }

  selectAuthorOrder(value: number): void {
    this.selection.set({ kind: 'order', value });
  }

  selectClaimedAuthorId(value: number): void {
    this.selection.set({ kind: 'claimedId', value });
  }

  selectNotListed(): void {
    this.selection.set({ kind: 'notListed' });
  }

  // Template-friendly narrowing helpers -- the AuthorSelection union's
  // `.value` isn't present on every variant, so the template (type-checked
  // under Angular's strictTemplates) reads selection state through these
  // instead of inline discriminant checks.
  isSelectedOrder(value: number): boolean {
    const sel = this.selection();
    return sel?.kind === 'order' && sel.value === value;
  }

  isSelectedClaimedId(value: number): boolean {
    const sel = this.selection();
    return sel?.kind === 'claimedId' && sel.value === value;
  }

  isSelectedNotListed(): boolean {
    return this.selection()?.kind === 'notListed';
  }

  async confirmSubmit(): Promise<void> {
    const job = this.metadataJob();
    const sel = this.selection();
    if (!job || !sel || this.busy()) return;

    this.errorMessage.set(null);
    this.errorCode.set(null);
    this.step.set('submitting');

    const claim = this.checkDoiResult()?.existingPaper;
    try {
      const res = await firstValueFrom(this.api.createSubmission({
        jobId: job.jobId,
        submissionType: claim ? 'CLAIM' : 'NEW',
        researcherAuthorOrder: !claim
          ? (sel.kind === 'order' ? sel.value : null)
          : undefined,
        claimedAuthorId: claim
          ? (sel.kind === 'claimedId' ? sel.value : null)
          : undefined,
        existingPaperId: claim ? claim.paperId : undefined,
      }));
      this.successStatus.set(res.status);
      this.step.set('success');
    } catch (err) {
      const { message, code, blocked } = paperSubmissionApiError(err);
      this.errorMessage.set(message);
      this.errorCode.set(code);
      this.step.set(blocked ? 'blocked' : 'preview');
    }
  }

  finish(): void {
    this.open.set(false);
    this.submitted.emit();
  }
}
