import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { AddPaperByDoiDialogComponent } from './add-paper-by-doi-dialog.component';
import { environment } from '../../../environments/environment';

const SUBMISSIONS_BASE = `${environment.apiBaseUrl}/paper-submissions`;
const METADATA_BASE = `${environment.apiBaseUrl}/paper-metadata`;

// fixture.whenStable() only reliably observes the FIRST awaited hop of a
// chained async method under this project's Vitest-based `ng test`
// harness -- a `firstValueFrom(...)` chain two HTTP calls deep (check-doi
// then createMetadataJob then resolveJob) silently stops updating signals
// visibly to the test past that first hop. Fake timers + advanceTimersByTimeAsync(0)
// (used for the real polling delays below too) reliably drains every
// microtask hop instead, so it's used as the one settle primitive
// throughout this file, not just for the timed polling tests.
const settle = () => vi.advanceTimersByTimeAsync(0);

const SUCCEEDED_JOB = (jobId: number, suggestedAuthorOrder: number | null = 2) => ({
  jobId,
  status: 'SUCCEEDED',
  errorCode: null,
  errorMessage: null,
  suggestedAuthorOrder,
  result: {
    paper_title: 'A Paper', journal: 'A Journal', year: 2024,
    authors: [{ name: 'A. One', orcid: null, affiliation: null }, { name: 'B. Two', orcid: null, affiliation: null }],
    abstract: 'Abstract.',
  },
});

describe('AddPaperByDoiDialogComponent', () => {
  let httpMock: HttpTestingController;

  beforeEach(() => {
    vi.useFakeTimers();
    TestBed.configureTestingModule({
      imports: [AddPaperByDoiDialogComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
    vi.useRealTimers();
  });

  it('starts closed, opens with a clean slate', () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    expect(c.open()).toBe(false);
    c.openDialog();
    expect(c.open()).toBe(true);
    expect(c.step()).toBe('input');
    httpMock.expectNone(() => true);
  });

  it('a blank DOI never calls the API', () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('   ');
    c.submitDoi();
    expect(c.step()).toBe('input');
    httpMock.expectNone(() => true);
  });

  it('invalid_doi from check-doi returns to input with the mapped message', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('not-a-doi');
    c.submitDoi();
    expect(c.step()).toBe('checking');

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=not-a-doi`)
      .flush({ error: 'invalid_doi' }, { status: 400, statusText: 'Bad Request' });
    await settle();

    expect(c.step()).toBe('input');
    expect(c.errorCode()).toBe('invalid_doi');
    expect(c.errorMessage()).toContain('valid DOI');
  });

  it('a NEW submission (no existing paper) reaches preview with the suggested author pre-selected', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/new');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fnew`)
      .flush({ doi: '10.1/new', existingPaper: null });
    await settle();

    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush(SUCCEEDED_JOB(1, 2));
    await settle();

    expect(c.step()).toBe('preview');
    expect(c.isClaim()).toBe(false);
    expect(c.metadataAuthors().length).toBe(2);
    expect(c.isSelectedOrder(2)).toBe(true);
    expect(c.canSubmit()).toBe(true);
  });

  it('a CLAIM shows the FULL author list (not just unlinked rows) and the existing paper\'s own title/journal/year, never the job\'s', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/claim');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fclaim`).flush({
      doi: '10.1/claim',
      existingPaper: {
        paperId: 55,
        title: 'Existing Paper',
        journal: 'Existing Journal',
        year: 2019,
        authors: [
          { authorId: 1, authorOrder: 1, name: 'Already Linked', hasUser: true },
          { authorId: 2, authorOrder: 2, name: 'Open Slot', hasUser: false },
        ],
      },
    });
    await settle();

    // SUCCEEDED_JOB's title ('A Paper') is deliberately different from
    // existingPaper.title -- a CLAIM must never surface it.
    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush(SUCCEEDED_JOB(2, null));
    await settle();

    expect(c.step()).toBe('preview');
    expect(c.isClaim()).toBe(true);
    // Bug fix regression check: the full, unfiltered list comes through --
    // this used to be filtered down to just the unlinked row.
    expect(c.claimAuthors().length).toBe(2);
    expect(c.claimAuthors().map((a) => a.authorId)).toEqual([1, 2]);
    expect(c.checkDoiResult()?.existingPaper?.title).toBe('Existing Paper');
    expect(c.checkDoiResult()?.existingPaper?.journal).toBe('Existing Journal');
    expect(c.checkDoiResult()?.existingPaper?.year).toBe(2019);
    // No suggestedAuthorOrder pre-selection on a CLAIM -- nothing picked yet.
    expect(c.canSubmit()).toBe(false);

    c.selectClaimedAuthorId(2);
    expect(c.isSelectedClaimedId(2)).toBe(true);
    expect(c.canSubmit()).toBe(true);
  });

  it('a CLAIM with zero stored authorships shows an empty list, not a crash', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/claim-empty');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fclaim-empty`).flush({
      doi: '10.1/claim-empty',
      existingPaper: { paperId: 56, title: 'Existing Paper', journal: null, year: null, authors: [] },
    });
    await settle();

    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush(SUCCEEDED_JOB(3, null));
    await settle();

    expect(c.step()).toBe('preview');
    expect(c.claimAuthors().length).toBe(0);
    expect(c.canSubmit()).toBe(false);

    c.selectNotListed();
    expect(c.canSubmit()).toBe(true);
  });

  it('"I\'m not in this list" is a real, distinct selection -- not the same as nothing picked', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    expect(c.canSubmit()).toBe(false);
    c.selectNotListed();
    expect(c.isSelectedNotListed()).toBe(true);
    expect(c.canSubmit()).toBe(true);
  });

  it('polls while the metadata job is still QUEUED, then proceeds once it succeeds', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/slow');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fslow`)
      .flush({ doi: '10.1/slow', existingPaper: null });
    await settle();

    httpMock.expectOne(`${METADATA_BASE}/jobs/`)
      .flush({ jobId: 9, status: 'QUEUED', errorCode: null, errorMessage: null, suggestedAuthorOrder: null, result: null });
    await settle();

    expect(c.step()).toBe('checking');
    httpMock.expectNone(`${METADATA_BASE}/jobs/9/`);

    await vi.advanceTimersByTimeAsync(1500);
    httpMock.expectOne(`${METADATA_BASE}/jobs/9/`).flush(SUCCEEDED_JOB(9, 1));
    await settle();

    expect(c.step()).toBe('preview');
  });

  it('gives up after the poll budget is exhausted and lets the user retry', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/stuck');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fstuck`)
      .flush({ doi: '10.1/stuck', existingPaper: null });
    await settle();

    httpMock.expectOne(`${METADATA_BASE}/jobs/`)
      .flush({ jobId: 3, status: 'QUEUED', errorCode: null, errorMessage: null, suggestedAuthorOrder: null, result: null });
    await settle();

    // 20 poll attempts, every one still QUEUED.
    for (let i = 0; i < 20; i++) {
      await vi.advanceTimersByTimeAsync(1500);
      httpMock.expectOne(`${METADATA_BASE}/jobs/3/`)
        .flush({ jobId: 3, status: 'QUEUED', errorCode: null, errorMessage: null, suggestedAuthorOrder: null, result: null });
      await settle();
    }

    expect(c.pollTimedOut()).toBe(true);
    expect(c.step()).toBe('checking');

    c.retryAfterTimeout();
    expect(c.pollTimedOut()).toBe(false);
    expect(c.step()).toBe('input');
  });

  it('a FAILED metadata job returns to input with the mapped error', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/failed');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Ffailed`)
      .flush({ doi: '10.1/failed', existingPaper: null });
    await settle();

    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush({
      jobId: 4, status: 'FAILED', errorCode: 'NOT_FOUND',
      errorMessage: null, suggestedAuthorOrder: null, result: null,
    });
    await settle();

    expect(c.step()).toBe('input');
    expect(c.errorCode()).toBe('NOT_FOUND');
    expect(c.errorMessage()).toContain("couldn't find");
  });

  it('a NEW job that SUCCEEDED with an empty title returns to input with a clear error', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/no-title');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fno-title`)
      .flush({ doi: '10.1/no-title', existingPaper: null });
    await settle();

    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush({
      jobId: 5, status: 'SUCCEEDED', errorCode: null, errorMessage: null, suggestedAuthorOrder: null,
      result: { paper_title: '', journal: 'Some Journal', year: 2020, authors: [], abstract: null },
    });
    await settle();

    expect(c.step()).toBe('input');
    expect(c.errorMessage()).toContain("couldn't read this paper's title");
  });

  it('a NEW job that SUCCEEDED with a title but no authors stays on preview and offers manual author-position entry', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/no-authors');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fno-authors`)
      .flush({ doi: '10.1/no-authors', existingPaper: null });
    await settle();

    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush({
      jobId: 6, status: 'SUCCEEDED', errorCode: null, errorMessage: null, suggestedAuthorOrder: null,
      result: { paper_title: 'A Thin Paper', journal: 'Some Journal', year: 2020, authors: [], abstract: null },
    });
    await settle();

    expect(c.step()).toBe('preview');
    expect(c.metadataAuthors().length).toBe(0);
    expect(c.canSubmit()).toBe(false);

    // Invalid entries don't enable Submit.
    c.manualOrderInput.set('0');
    c.confirmManualOrder();
    expect(c.manualOrderError()).toBeTruthy();
    expect(c.canSubmit()).toBe(false);

    c.manualOrderInput.set('not-a-number');
    c.confirmManualOrder();
    expect(c.manualOrderError()).toBeTruthy();
    expect(c.canSubmit()).toBe(false);

    // A valid positive integer enables Submit and feeds confirmSubmit().
    c.manualOrderInput.set('3');
    c.confirmManualOrder();
    expect(c.manualOrderError()).toBeNull();
    expect(c.canSubmit()).toBe(true);
    expect(c.selectedManualOrder()).toBe(3);

    c.confirmSubmit();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/`);
    expect(req.request.body.researcherAuthorOrder).toBe(3);
    req.flush({ submissionId: 10, status: 'PENDING_REVIEW' });
    await settle();
    expect(c.step()).toBe('success');
  });

  it('"I don\'t know" still works when the NEW job has no authors, sending a null author order', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/no-authors-2');
    c.submitDoi();

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fno-authors-2`)
      .flush({ doi: '10.1/no-authors-2', existingPaper: null });
    await settle();

    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush({
      jobId: 7, status: 'SUCCEEDED', errorCode: null, errorMessage: null, suggestedAuthorOrder: null,
      result: { paper_title: 'Another Thin Paper', journal: null, year: null, authors: [], abstract: null },
    });
    await settle();

    c.selectNotListed();
    expect(c.canSubmit()).toBe(true);

    c.confirmSubmit();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/`);
    expect(req.request.body.researcherAuthorOrder).toBeNull();
    req.flush({ submissionId: 11, status: 'PENDING_REVIEW' });
    await settle();
    expect(c.step()).toBe('success');
  });

  it('a blocked error (already_linked) on submit goes to the terminal blocked step', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/x');
    c.submitDoi();
    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fx`).flush({ doi: '10.1/x', existingPaper: null });
    await settle();
    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush(SUCCEEDED_JOB(1, 1));
    await settle();

    c.confirmSubmit();
    httpMock.expectOne(`${SUBMISSIONS_BASE}/`)
      .flush({ error: 'already_linked' }, { status: 409, statusText: 'Conflict' });
    await settle();

    expect(c.step()).toBe('blocked');
    expect(c.errorCode()).toBe('already_linked');
  });

  it('a retryable error (invalid_author_order) on submit returns to preview, not blocked', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/y');
    c.submitDoi();
    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fy`).flush({ doi: '10.1/y', existingPaper: null });
    await settle();
    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush(SUCCEEDED_JOB(1, 1));
    await settle();

    c.confirmSubmit();
    httpMock.expectOne(`${SUBMISSIONS_BASE}/`)
      .flush({ error: 'invalid_author_order' }, { status: 400, statusText: 'Bad Request' });
    await settle();

    expect(c.step()).toBe('preview');
    expect(c.errorCode()).toBe('invalid_author_order');
  });

  it('on success, shows the returned status and finish() closes + emits submitted', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    let emitted = 0;
    c.submitted.subscribe(() => emitted++);

    c.openDialog();
    c.doiInput.set('10.1/z');
    c.submitDoi();
    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fz`).flush({ doi: '10.1/z', existingPaper: null });
    await settle();
    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush(SUCCEEDED_JOB(1, 1));
    await settle();

    c.confirmSubmit();
    httpMock.expectOne(`${SUBMISSIONS_BASE}/`).flush({ submissionId: 1, status: 'REVIEWER_UNASSIGNED' });
    await settle();

    expect(c.step()).toBe('success');
    expect(c.successStatus()).toBe('REVIEWER_UNASSIGNED');

    c.finish();
    expect(c.open()).toBe(false);
    expect(emitted).toBe(1);
  });

  it('closeDialog() is a no-op while busy (checking/submitting)', async () => {
    const fixture = TestBed.createComponent(AddPaperByDoiDialogComponent);
    const c = fixture.componentInstance;
    c.openDialog();
    c.doiInput.set('10.1/busy');
    c.submitDoi();
    expect(c.step()).toBe('checking');

    c.closeDialog();
    expect(c.open()).toBe(true); // still open -- busy

    httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fbusy`).flush({ doi: '10.1/busy', existingPaper: null });
    await settle();
    httpMock.expectOne(`${METADATA_BASE}/jobs/`).flush(SUCCEEDED_JOB(1, 1));
    await settle();

    c.closeDialog();
    expect(c.open()).toBe(false); // idle now -- closes normally
  });
});
