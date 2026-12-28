// Manual paper-entry flow: form -> duplicate review (if any candidates
// are found) -> explicit confirm-and-create -> success state with the
// existing paper-detail modal (there is no dedicated paper detail PAGE
// in this app today -- paper-detail-modal.component.ts is the existing
// mechanism every other screen uses to show one paper's details, so
// this reuses it rather than inventing a new page).
import { CommonModule } from '@angular/common';
import { Component, inject, signal } from '@angular/core';
import { FormBuilder, FormGroup, ReactiveFormsModule, Validators } from '@angular/forms';
import { HttpErrorResponse } from '@angular/common/http';
import { Router } from '@angular/router';
import { PaperDetailModalComponent } from '../../../components/paper-detail-modal/paper-detail-modal.component';
import { ManualPaperEntryApiService } from './manual-paper-entry-api.service';
import { AuthorInput, DuplicateCandidate } from './manual-paper-entry.models';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';

type Step = 'form' | 'duplicateReview' | 'success';

@Component({
  selector: 'app-manual-paper-entry',
  standalone: true,
  imports: [PageHeaderComponent, CommonModule, ReactiveFormsModule, PaperDetailModalComponent],
  templateUrl: './manual-paper-entry.component.html',
})
export class ManualPaperEntryComponent {
  private readonly fb = inject(FormBuilder);
  private readonly api = inject(ManualPaperEntryApiService);
  private readonly router = inject(Router);

  readonly step = signal<Step>('form');
  readonly checking = signal(false);
  readonly submitting = signal(false);
  readonly apiError = signal<string | null>(null);
  readonly doiExactMatch = signal<DuplicateCandidate | null>(null);
  readonly titleCandidates = signal<DuplicateCandidate[]>([]);
  readonly createdPaperId = signal<number | null>(null);
  // The year prefillYear() put in the form; null once there is none.
  readonly prefilledYear = signal<number | null>(null);

  readonly form: FormGroup = this.fb.group({
    title: ['', [Validators.required, Validators.minLength(5)]],
    doi: [''],
    abstract: [''],
    pubYear: [null],
    journalName: [''],
    volume: [''],
    issue: [''],
    pages: [''],
    url: [''],
    authorsRaw: [''], // one author per line; parsed in authorsPayload()
  });

  // Fills the year of the journal issue when the DOI field is left. A year
  // the person typed is never replaced.
  prefillYear(): void {
    const doi = this.form.value.doi?.trim();
    if (!doi || !this.canPrefillYear()) return;
    this.api.issueYear(doi).subscribe({
      next: ({ year }) => {
        if (doi !== this.form.value.doi?.trim() || !this.canPrefillYear()) return;
        this.form.patchValue({ pubYear: year });
        this.prefilledYear.set(year);
      },
      error: () => {},        // the person can still type it
    });
  }

  private canPrefillYear(): boolean {
    const current = this.form.value.pubYear;
    return !current || current === this.prefilledYear();
  }

  private authorsPayload(): AuthorInput[] {
    const raw = (this.form.value.authorsRaw || '') as string;
    return raw
      .split('\n')
      .map((line) => line.trim())
      .filter((line) => line.length > 0)
      .map((name_raw, i) => ({ name_raw, author_order: i + 1 }));
  }

  private buildCreateBody(confirmDespiteDuplicates: boolean) {
    const v = this.form.value;
    return {
      title: (v.title || '').trim(),
      doi: v.doi?.trim() || undefined,
      abstract: v.abstract?.trim() || undefined,
      pub_year: v.pubYear ? Number(v.pubYear) : undefined,
      journal_name: v.journalName?.trim() || undefined,
      volume: v.volume?.trim() || undefined,
      issue: v.issue?.trim() || undefined,
      pages: v.pages?.trim() || undefined,
      url: v.url?.trim() || undefined,
      authors: this.authorsPayload(),
      confirm_despite_duplicates: confirmDespiteDuplicates,
    };
  }

  // Entry point from the form: always checks for duplicates first (never
  // skips straight to create) -- the duplicate-review step is mandatory
  // whenever the server finds something, never silently bypassed.
  //
  // The explicit busy-guard below is required, not redundant with the
  // template's [disabled] bindings: a <form (ngSubmit)> also fires on an
  // Enter keypress in any text field, which bypasses a disabled SUBMIT
  // BUTTON entirely (disabling a button only blocks clicking it, not the
  // form's own submit event) -- two Enter presses close together, before
  // the first checking()/submitting() signal update has had a chance to
  // re-render, could otherwise fire this twice.
  submitForm(): void {
    if (this.checking() || this.submitting()) {
      return;
    }
    if (this.form.invalid) {
      this.form.markAllAsTouched();
      return;
    }
    this.apiError.set(null);
    this.checking.set(true);
    const title = (this.form.value.title || '').trim();
    const doi = this.form.value.doi?.trim() || undefined;

    this.api.checkDuplicates({ title, doi }).subscribe({
      next: (res) => {
        this.checking.set(false);
        if (res.doiExactMatch || res.titleCandidates.length > 0) {
          this.doiExactMatch.set(res.doiExactMatch);
          this.titleCandidates.set(res.titleCandidates);
          this.step.set('duplicateReview');
        } else {
          this.createPaper(false);
        }
      },
      error: (err: HttpErrorResponse) => {
        this.checking.set(false);
        this.apiError.set(this.describeError(err));
      },
    });
  }

  cancelDuplicateReview(): void {
    this.step.set('form');
    this.doiExactMatch.set(null);
    this.titleCandidates.set([]);
  }

  // Only reachable from the duplicate-review step, and only when there
  // was no exact DOI match (that is never bypassable -- see the template:
  // the "continue anyway" action is not rendered at all when
  // doiExactMatch() is set).
  continueDespiteDuplicates(): void {
    if (this.submitting()) {
      return;
    }
    this.createPaper(true);
  }

  private createPaper(confirmDespiteDuplicates: boolean): void {
    this.submitting.set(true);
    this.apiError.set(null);
    this.api.create(this.buildCreateBody(confirmDespiteDuplicates)).subscribe({
      next: (res) => {
        this.submitting.set(false);
        if ('error' in res) {
          if (res.error === 'doi_conflict') {
            this.doiExactMatch.set(res.existingPaper);
            this.titleCandidates.set([]);
          } else {
            this.doiExactMatch.set(null);
            this.titleCandidates.set(res.titleCandidates);
          }
          this.step.set('duplicateReview');
          return;
        }
        this.createdPaperId.set(res.paperId);
        this.step.set('success');
      },
      error: (err: HttpErrorResponse) => {
        this.submitting.set(false);
        this.apiError.set(this.describeError(err));
      },
    });
  }

  private describeError(err: HttpErrorResponse): string {
    if (err.status === 403) return 'You do not have permission to add papers.';
    if (err.status === 400) return 'Some fields are invalid. Please check the form and try again.';
    return 'Something went wrong while contacting the server. Please try again.';
  }

  startAnother(): void {
    this.form.reset();
    this.prefilledYear.set(null);
    this.createdPaperId.set(null);
    this.doiExactMatch.set(null);
    this.titleCandidates.set([]);
    this.step.set('form');
  }

  goToSearch(): void {
    this.router.navigate(['/search']);
  }
}
