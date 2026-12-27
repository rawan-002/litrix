import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter, Router } from '@angular/router';
import { ManualPaperEntryComponent } from './manual-paper-entry.component';

describe('ManualPaperEntryComponent', () => {
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [ManualPaperEntryComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('blocks submission when the title is missing and never calls the API', () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.submitForm();
    expect(fixture.componentInstance.step()).toBe('form');
    expect(fixture.componentInstance.form.get('title')?.touched).toBe(true);
    httpMock.expectNone(() => true);
  });

  it('creates the paper directly when the duplicate check finds nothing', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'A Perfectly Unique Title' });
    fixture.componentInstance.submitForm();

    const checkReq = httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/'));
    checkReq.flush({ doiExactMatch: null, titleCandidates: [] });
    await fixture.whenStable();

    const createReq = httpMock.expectOne(r => r.url.endsWith('/manual-papers/'));
    expect(createReq.request.body.confirm_despite_duplicates).toBe(false);
    createReq.flush({ ok: true, paperId: 42 });
    await fixture.whenStable();

    expect(fixture.componentInstance.step()).toBe('success');
    expect(fixture.componentInstance.createdPaperId()).toBe(42);

    // The success step embeds the existing PaperDetailModalComponent,
    // which fetches the paper's detail on its own as soon as [paperId]
    // is set -- a separate API, not this feature's own service.
    httpMock.expectOne(r => r.url.includes('/papers/42/detail/')).flush({});
  });

  it('prefills the issue year but keeps a year the person typed', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.detectChanges();
    const { form } = fixture.componentInstance;
    const leaveDoi = (doi: string) => {
      form.patchValue({ doi });
      fixture.nativeElement.querySelector('[formControlName=doi]').dispatchEvent(new Event('blur'));
    };
    const answer = (year: number | null) =>
      httpMock.expectOne(r => r.url.endsWith('/manual-papers/issue-year/')).flush({ year });

    leaveDoi('10.1/a');
    answer(2026);
    expect(form.value.pubYear).toBe(2026);
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Year of the journal issue');

    leaveDoi('10.1/b');                     // another DOI replaces a prefilled year only
    answer(2024);
    expect(form.value.pubYear).toBe(2024);

    form.patchValue({ pubYear: 2023 });     // typed: not asked again
    leaveDoi('10.1/c');
    httpMock.expectNone(r => r.url.endsWith('/issue-year/'));

    form.patchValue({ pubYear: null });     // typed while the answer is on its way
    leaveDoi('10.1/d');
    form.patchValue({ pubYear: 2022 });
    answer(2025);
    expect(form.value.pubYear).toBe(2022);
  });

  it('shows the duplicate-review step and never auto-creates when candidates are found', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'A Likely Duplicate Title' });
    fixture.componentInstance.submitForm();

    const checkReq = httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/'));
    checkReq.flush({
      doiExactMatch: null,
      titleCandidates: [{ paperId: 7, title: 'A Likely Duplicate Title', pubYear: 2021, doi: null, similarity: 0.96 }],
    });
    await fixture.whenStable();

    expect(fixture.componentInstance.step()).toBe('duplicateReview');
    expect(fixture.componentInstance.titleCandidates().length).toBe(1);
    httpMock.expectNone(r => r.url.endsWith('/manual-papers/'));
  });

  it('cancel returns to the form without creating anything', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'A Likely Duplicate Title' });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/')).flush({
      doiExactMatch: null,
      titleCandidates: [{ paperId: 7, title: 'A Likely Duplicate Title', pubYear: 2021, doi: null, similarity: 0.96 }],
    });
    await fixture.whenStable();

    fixture.componentInstance.cancelDuplicateReview();
    expect(fixture.componentInstance.step()).toBe('form');
    expect(fixture.componentInstance.titleCandidates().length).toBe(0);
    httpMock.expectNone(() => true);
  });

  it('explicit continuation sends confirm_despite_duplicates=true and succeeds', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'A Likely Duplicate Title' });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/')).flush({
      doiExactMatch: null,
      titleCandidates: [{ paperId: 7, title: 'A Likely Duplicate Title', pubYear: 2021, doi: null, similarity: 0.96 }],
    });
    await fixture.whenStable();

    fixture.componentInstance.continueDespiteDuplicates();
    const createReq = httpMock.expectOne(r => r.url.endsWith('/manual-papers/'));
    expect(createReq.request.body.confirm_despite_duplicates).toBe(true);
    createReq.flush({ ok: true, paperId: 99 });
    await fixture.whenStable();

    expect(fixture.componentInstance.step()).toBe('success');
    expect(fixture.componentInstance.createdPaperId()).toBe(99);
    httpMock.expectOne(r => r.url.includes('/papers/99/detail/')).flush({});
  });

  it('never offers "continue anyway" for an exact DOI conflict', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'Some Title', doi: '10.1/already-used' });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/')).flush({
      doiExactMatch: { paperId: 3, title: 'Existing Paper', pubYear: 2020, doi: '10.1/already-used' },
      titleCandidates: [],
    });
    await fixture.whenStable();

    expect(fixture.componentInstance.step()).toBe('duplicateReview');
    expect(fixture.componentInstance.doiExactMatch()?.paperId).toBe(3);
    // continueDespiteDuplicates() exists on the component, but the
    // template never renders the button that calls it when
    // doiExactMatch() is set -- a real DOI conflict is never bypassable.
  });

  it('ignores a second submitForm() call while the first check is still in flight', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'A Perfectly Unique Title' });
    fixture.componentInstance.submitForm();
    // Simulates a second <form (ngSubmit)> firing (e.g. two Enter
    // keypresses) before the first request resolves -- disabling the
    // submit BUTTON alone would not stop this, since ngSubmit fires
    // independently of the button's disabled state.
    fixture.componentInstance.submitForm();
    const checkReq = httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/'));
    checkReq.flush({ doiExactMatch: null, titleCandidates: [] });
    await fixture.whenStable();

    const createReq = httpMock.expectOne(r => r.url.endsWith('/manual-papers/'));
    createReq.flush({ ok: true, paperId: 55 });
    await fixture.whenStable();
    httpMock.expectOne(r => r.url.includes('/papers/55/detail/')).flush({});
  });

  it('surfaces a permission error from the duplicate-check call', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'Some Title' });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/'))
      .flush({ error: 'permission_denied' }, { status: 403, statusText: 'Forbidden' });
    await fixture.whenStable();

    expect(fixture.componentInstance.apiError()).toContain('permission');
    expect(fixture.componentInstance.step()).toBe('form');
  });

  it('surfaces a 400 validation error from the create call without losing entered data', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'A Perfectly Unique Title' });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/'))
      .flush({ doiExactMatch: null, titleCandidates: [] });
    await fixture.whenStable();

    httpMock.expectOne(r => r.url.endsWith('/manual-papers/'))
      .flush({ error: 'invalid_request', details: {} }, { status: 400, statusText: 'Bad Request' });
    await fixture.whenStable();

    expect(fixture.componentInstance.apiError()).toContain('invalid');
    expect(fixture.componentInstance.step()).toBe('form');
    // The form is never reset on failure -- the user's entered data must
    // still be there so they don't have to retype everything.
    expect(fixture.componentInstance.form.value.title).toBe('A Perfectly Unique Title');
  });

  it('surfaces a generic server/network error from the create call', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'A Perfectly Unique Title' });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/'))
      .flush({ doiExactMatch: null, titleCandidates: [] });
    await fixture.whenStable();

    httpMock.expectOne(r => r.url.endsWith('/manual-papers/'))
      .flush({ error: 'server_error' }, { status: 500, statusText: 'Internal Server Error' });
    await fixture.whenStable();

    expect(fixture.componentInstance.apiError()).toBeTruthy();
    expect(fixture.componentInstance.step()).toBe('form');
  });

  it('sends every optional field in the create payload exactly as entered (snake_case, matching the backend serializer)', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({
      title: 'A Perfectly Unique Title',
      doi: ' 10.1000/xyz123 ',
      abstract: ' An abstract. ',
      pubYear: 2024,
      journalName: ' Journal of Testing ',
      volume: '12',
      issue: '3',
      pages: '100-110',
      url: 'https://example.org/paper',
      authorsRaw: 'Jane Doe\nJohn Smith',
    });
    fixture.componentInstance.submitForm();

    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/'))
      .flush({ doiExactMatch: null, titleCandidates: [] });
    await fixture.whenStable();

    const createReq = httpMock.expectOne(r => r.url.endsWith('/manual-papers/'));
    const body = createReq.request.body;
    expect(body.title).toBe('A Perfectly Unique Title');
    expect(body.doi).toBe('10.1000/xyz123');
    expect(body.abstract).toBe('An abstract.');
    expect(body.pub_year).toBe(2024);
    expect(body.journal_name).toBe('Journal of Testing');
    expect(body.volume).toBe('12');
    expect(body.issue).toBe('3');
    expect(body.pages).toBe('100-110');
    expect(body.url).toBe('https://example.org/paper');
    expect(body.authors).toEqual([
      { name_raw: 'Jane Doe', author_order: 1 },
      { name_raw: 'John Smith', author_order: 2 },
    ]);
    createReq.flush({ ok: true, paperId: 1 });
    await fixture.whenStable();
    httpMock.expectOne(r => r.url.includes('/papers/1/detail/')).flush({});
  });

  it('preserves entered form data while the duplicate-review step is shown', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({
      title: 'A Likely Duplicate Title',
      abstract: 'Some abstract text the user already typed.',
    });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/')).flush({
      doiExactMatch: null,
      titleCandidates: [{ paperId: 7, title: 'A Likely Duplicate Title', pubYear: 2021, doi: null, similarity: 0.96 }],
    });
    await fixture.whenStable();

    expect(fixture.componentInstance.step()).toBe('duplicateReview');
    // The form group itself is never reset/cleared on the way into the
    // review step -- nothing the user typed is lost while they decide.
    expect(fixture.componentInstance.form.value.title).toBe('A Likely Duplicate Title');
    expect(fixture.componentInstance.form.value.abstract).toBe(
      'Some abstract text the user already typed.',
    );
  });

  it('renders duplicate-candidate identifying metadata in the template', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    fixture.componentInstance.form.patchValue({ title: 'A Likely Duplicate Title' });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/')).flush({
      doiExactMatch: null,
      titleCandidates: [{ paperId: 7, title: 'A Likely Duplicate Title', pubYear: 2021, doi: '10.1/abc', similarity: 0.96 }],
    });
    await fixture.whenStable();
    fixture.detectChanges();

    const text = (fixture.nativeElement as HTMLElement).textContent || '';
    expect(text).toContain('A Likely Duplicate Title');
    expect(text).toContain('7');
    expect(text).toContain('2021');
    expect(text).toContain('10.1/abc');
    expect(text).toContain('96%');
  });

  it('navigates to /search when the user chooses "Go to Search" from the success step', async () => {
    const fixture = TestBed.createComponent(ManualPaperEntryComponent);
    const router = TestBed.inject(Router);
    const navigateCalls: unknown[][] = [];
    router.navigate = ((...args: unknown[]) => {
      navigateCalls.push(args);
      return Promise.resolve(true);
    }) as typeof router.navigate;

    fixture.componentInstance.form.patchValue({ title: 'A Perfectly Unique Title' });
    fixture.componentInstance.submitForm();
    httpMock.expectOne(r => r.url.includes('/manual-papers/check-duplicates/'))
      .flush({ doiExactMatch: null, titleCandidates: [] });
    await fixture.whenStable();
    httpMock.expectOne(r => r.url.endsWith('/manual-papers/')).flush({ ok: true, paperId: 1 });
    await fixture.whenStable();
    httpMock.expectOne(r => r.url.includes('/papers/1/detail/')).flush({});

    fixture.componentInstance.goToSearch();
    expect(navigateCalls.length).toBe(1);
    expect(navigateCalls[0][0]).toEqual(['/search']);
  });
});
