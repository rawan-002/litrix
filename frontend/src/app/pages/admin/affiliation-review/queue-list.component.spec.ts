import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { QueueListComponent } from './queue-list.component';
import { environment } from '../../../../environments/environment';

const BASE = `${environment.apiBaseUrl}/affiliation-review`;

function page(papers: unknown[], total: number, limit = 25, offset = 0) {
  return { papers, total, limit, offset };
}

function fakePaper(paperId: number, title = 'A Paper') {
  return {
    paperId, title, pubYear: 2025, doi: '10.1/x', verificationSource: null,
    authors: ['A. Author'], identityCheck: null as unknown,
  };
}

function fakePapers(n: number, startId: number) {
  return Array.from({ length: n }, (_, i) => fakePaper(startId + i));
}

describe('QueueListComponent', () => {
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [QueueListComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('defaults to yearMin=2024, no hasDoi filter, the component\'s own page size', () => {
    TestBed.createComponent(QueueListComponent);
    const req = httpMock.expectOne(`${BASE}/papers/?yearMin=2024&limit=25&offset=0`);
    req.flush(page([], 0));
  });

  it('switching to "All years" sends an EXPLICIT empty yearMin, not an omitted one', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    httpMock.expectOne(`${BASE}/papers/?yearMin=2024&limit=25&offset=0`).flush(page([], 0));
    await fixture.whenStable();

    fixture.componentInstance.setYearFilter('all');
    const req = httpMock.expectOne(`${BASE}/papers/?yearMin=&limit=25&offset=0`);
    req.flush(page([], 0));
  });

  it('the has-DOI filter resets to offset 0 and is included in the query', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    httpMock.expectOne(`${BASE}/papers/?yearMin=2024&limit=25&offset=0`).flush(page([], 0));
    await fixture.whenStable();

    fixture.componentInstance.setHasDoiFilter('true');
    const req = httpMock.expectOne(`${BASE}/papers/?yearMin=2024&hasDoi=true&limit=25&offset=0`);
    req.flush(page([], 0));
  });

  it('shows the printed Web of Science address and the full date, and nothing on other papers', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    const evidence = {
      wosId: 'WOS:000111', url: 'https://www.webofscience.com/wos/woscc/full-record/WOS:000111',
      documentType: 'Article', exportDate: '2026-12-23',
      members: [{ userId: 5, member: 'Ali Alharbi', printedName: 'Alharbi, A.', addresses: ['Al Baha Univ, Al Baha'] }],
    };
    httpMock.expectOne(`${BASE}/papers/?yearMin=2024&limit=25&offset=0`).flush(
      page([{ ...fakePaper(1), pubDateDisplay: '8 Dec 2025', wosEvidence: evidence }, fakePaper(2)], 2));
    await fixture.whenStable();
    fixture.detectChanges();
    const [first, second] = fixture.nativeElement.querySelectorAll('ul > li');
    for (const part of ['8 Dec 2025', 'WOS:000111', 'Alharbi, A.', 'Al Baha Univ, Al Baha']) {
      expect(first.textContent).toContain(part);
    }
    expect(second.textContent).not.toContain('Web of Science');
  });

  it('shows why the identity check sent a paper here, and nothing on other papers', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    const flagged = {
      ...fakePaper(1),
      identityCheck: {
        status: 'other_unit', possibleShift: true,
        members: [{
          status: 'other_unit', affiliation: 'Faculty of Medicine, Al-Baha University', middleInitialConflict: true,
          message: 'M. Alghamdi: the author printed as "Mohammed A Alghamdi" belongs to another Al-Baha college or unit.',
        }],
      },
    };
    httpMock.expectOne(r => r.url.includes('/papers/')).flush(page([flagged, fakePaper(2)], 2));
    await fixture.whenStable();
    fixture.detectChanges();

    const el: HTMLElement = fixture.nativeElement;
    // Cards: inside the paper's card. Table: a full-width row under the paper.
    expect(el.querySelectorAll('ul > li').length).toBe(2);
    expect(el.querySelectorAll('tbody > tr').length).toBe(3);
    for (const reason of [el.querySelectorAll('ul > li')[0], el.querySelectorAll('tbody > tr')[1]]) {
      expect(reason.textContent).toContain('belongs to another Al-Baha college or unit');
      expect(reason.textContent).toContain('Faculty of Medicine, Al-Baha University');
      expect(reason.textContent).toContain('weak evidence');
      expect(reason.textContent).toContain('may have mixed up affiliations');
    }
    expect(el.querySelectorAll('ul > li')[1].textContent).not.toContain('Author may not be our member');

    fixture.componentInstance.openDecide(flagged as never, false);
    fixture.detectChanges();
    expect(el.querySelector('.fixed')?.textContent).toContain('Author may not be our member');
  });

  it('shows a retry-able error state on load failure, never an empty-state lie', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    httpMock.expectOne(r => r.url.includes('/papers/'))
      .flush({ error: 'server_error' }, { status: 500, statusText: 'Server Error' });
    await fixture.whenStable();

    expect(fixture.componentInstance.loadFailed()).toBe(true);
  });

  it('pagination: hasNextPage/hasPrevPage follow offset+returned-count vs the server total', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    const c = fixture.componentInstance;
    // Page 1: 25 rows (a full page), server total = 30 -- 5 more exist.
    httpMock.expectOne(r => r.url.includes('/papers/')).flush(page(fakePapers(25, 1), 30, 25, 0));
    await fixture.whenStable();

    expect(c.hasNextPage()).toBe(true);  // 0 + 25 < 30
    expect(c.hasPrevPage()).toBe(false); // offset is 0

    c.nextPage();
    const req2 = httpMock.expectOne(r => r.url.includes('/papers/'));
    expect(req2.request.url).toContain('offset=25');
    // Page 2: the remaining 5 rows -- nothing left after this.
    req2.flush(page(fakePapers(5, 26), 30, 25, 25));
    await fixture.whenStable();

    expect(c.hasPrevPage()).toBe(true);  // offset is 25
    expect(c.hasNextPage()).toBe(false); // 25 + 5 == 30, not < 30
  });

  it('nextPage() is a no-op while a request is already in flight', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/papers/')).flush(page([fakePaper(1)], 100));
    await fixture.whenStable();

    c.nextPage();
    c.nextPage(); // second call while the first page-2 request is still in flight
    const reqs = httpMock.match(r => r.url.includes('/papers/'));
    expect(reqs.length).toBe(1);
    reqs[0].flush(page([fakePaper(2)], 100, 25, 25));
  });

  it('a successful decide removes the row and decrements the total, without a refetch', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/papers/')).flush(page([fakePaper(1), fakePaper(2)], 2));
    await fixture.whenStable();

    c.openDecide(c.papers()[0], true);
    c.decideReason.set('Confirmed via OpenAlex.');
    const confirmPromise = c.confirmDecide();

    const decideReq = httpMock.expectOne(`${BASE}/papers/1/decide/`);
    expect(decideReq.request.method).toBe('POST');
    expect(decideReq.request.body).toEqual({ decision: true, reason: 'Confirmed via OpenAlex.' });
    decideReq.flush({ ok: true, paperId: 1, attestationId: 10, decision: true, supersededAttestationIds: [] });
    await confirmPromise;

    expect(c.papers().map(p => p.paperId)).toEqual([2]);
    expect(c.total()).toBe(1);
    expect(c.decidingPaper()).toBeNull(); // dialog closed on success
  });

  it('a decide error shows the backend\'s own code/message and keeps the dialog open', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/papers/')).flush(page([fakePaper(1)], 1));
    await fixture.whenStable();

    c.openDecide(c.papers()[0], true);
    c.decideReason.set('Some reason.');
    const confirmPromise = c.confirmDecide();

    const decideReq = httpMock.expectOne(`${BASE}/papers/1/decide/`);
    decideReq.flush(
      { error: 'conflict_of_interest', message: 'you are linked as an author of this paper and may not decide its affiliation' },
      { status: 403, statusText: 'Forbidden' },
    );
    await confirmPromise;

    expect(c.papers().map(p => p.paperId)).toEqual([1]); // row NOT removed
    expect(c.decidingPaper()).not.toBeNull(); // dialog stays open
    expect(c.decideError()?.code).toBe('conflict_of_interest');
    expect(c.decideError()?.message).toContain('linked as an author');
  });

  it('a serializer-shaped error ({error, details}, no message) still produces a readable message', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/papers/')).flush(page([fakePaper(1)], 1));
    await fixture.whenStable();

    c.openDecide(c.papers()[0], true);
    c.decideReason.set('x');
    const confirmPromise = c.confirmDecide();

    const decideReq = httpMock.expectOne(`${BASE}/papers/1/decide/`);
    decideReq.flush(
      { error: 'invalid_request', details: { reason: ['This field may not be blank.'] } },
      { status: 400, statusText: 'Bad Request' },
    );
    await confirmPromise;

    expect(c.decideError()?.code).toBe('invalid_request');
    expect(c.decideError()?.message).toContain('reason');
  });

  it('the Confirm button is disabled until a non-empty reason is entered', async () => {
    const fixture = TestBed.createComponent(QueueListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/papers/')).flush(page([fakePaper(1)], 1));
    await fixture.whenStable();

    c.openDecide(c.papers()[0], true);
    expect(c.canConfirmDecide()).toBe(false);

    c.decideReason.set('   ');
    expect(c.canConfirmDecide()).toBe(false); // whitespace-only doesn't count

    c.decideReason.set('A real reason.');
    expect(c.canConfirmDecide()).toBe(true);
  });

  describe('search', () => {
    const url = (q: string, year = '', offset = 0, doi = '') =>
      `${BASE}/papers/?yearMin=${year}${doi && `&hasDoi=${doi}`}${q && `&q=${q}`}&limit=25&offset=${offset}`;
    const typingDelay = () => new Promise(r => setTimeout(r, 330));

    async function open(papers = fakePapers(25, 1), total = 60) {
      const fixture = TestBed.createComponent(QueueListComponent);
      httpMock.expectOne(url('', '2024')).flush(page(papers, total));
      await fixture.whenStable();
      fixture.detectChanges();
      const el: HTMLElement = fixture.nativeElement;
      const input = el.querySelector<HTMLInputElement>('#affiliation-review-search')!;
      const type = (text: string) => {
        input.value = text;
        input.dispatchEvent(new Event('input'));
        fixture.detectChanges();
      };
      const answer = async (address: string, papers: unknown[], total = papers.length) => {
        httpMock.expectOne(address).flush(page(papers, total));
        await fixture.whenStable();
        fixture.detectChanges();
      };
      return { fixture, c: fixture.componentInstance, el, input, type, answer };
    }

    it('has a label and a placeholder, and shows the paper ID on the row and the card', async () => {
      const { el, input } = await open([fakePaper(8078)], 1);
      expect(input.placeholder).toBe('Search by title, author, DOI or paper ID');
      expect(el.querySelector('label[for="affiliation-review-search"]')!.textContent).toContain('Search papers');
      expect(el.querySelector('ul li')!.textContent).toContain('ID 8078');
      expect(el.querySelector('tbody tr')!.textContent).toContain('ID 8078');
      expect(el.querySelector('[aria-label="Clear search"]')).toBeNull();
    });

    it('waits for the typing to stop, then searches all years from the first page', async () => {
      const { c, type, answer } = await open();
      c.nextPage();
      await answer(url('', '2024', 25), fakePapers(25, 26), 60);
      type('tour');
      type(' tour guide ');
      httpMock.expectNone(r => r.url.includes('q='));
      await typingDelay();
      expect(c.yearFilter()).toBe('all');
      expect(c.offset()).toBe(0);
      await answer(url('tour+guide'), [fakePaper(7)]);
      expect(c.total()).toBe(1);
    });

    it('clearing restores the year filter, even when the year was changed during the search', async () => {
      const { c, el, type, answer, fixture } = await open();
      type('tour');
      await typingDelay();
      await answer(url('tour'), [fakePaper(7)]);
      c.setYearFilter('2024');
      await answer(url('tour', '2024'), []);
      c.setYearFilter('all');
      await answer(url('tour'), [fakePaper(7)]);
      type('tour g');                       // a longer search is not a new start
      await typingDelay();
      await answer(url('tour+g'), []);
      el.querySelector<HTMLButtonElement>('[aria-label="Clear search"]')!.click();
      fixture.detectChanges();
      expect(c.searchText()).toBe('');
      await answer(url('', '2024'), fakePapers(25, 1), 60);
      expect(c.yearFilter()).toBe('2024');
    });

    it('keeps "All years" after clearing when that was the choice, and keeps the DOI filter', async () => {
      const { c, type, answer } = await open();
      c.setYearFilter('all');
      await answer(url(''), []);
      c.setHasDoiFilter('true');
      await answer(url('', '', 0, 'true'), []);
      type('x');
      await typingDelay();
      await answer(url('x', '', 0, 'true'), []);
      c.clearSearch();
      await answer(url('', '', 0, 'true'), []);
      expect(c.yearFilter()).toBe('all');
    });

    it('ignores an older response that arrives late', async () => {
      const { c, type, answer, fixture } = await open();
      type('old');
      await typingDelay();
      const older = httpMock.expectOne(url('old'));
      type('new');
      await typingDelay();
      await answer(url('new'), [fakePaper(2)]);
      older.flush(page(fakePapers(3, 50), 3));
      await fixture.whenStable();
      expect(c.papers().map(p => p.paperId)).toEqual([2]);
      expect(c.total()).toBe(1);
      expect(c.loading()).toBe(false);
    });

    it('an older failure that arrives late shows no error and does not end the loading', async () => {
      const { c, type, answer, fixture } = await open();
      type('old');
      await typingDelay();
      const older = httpMock.expectOne(url('old'));
      type('new');
      await typingDelay();
      older.flush({ error: 'x' }, { status: 500, statusText: 'Server Error' });
      await fixture.whenStable();
      expect(c.loadFailed()).toBe(false);
      expect(c.loading()).toBe(true);
      await answer(url('new'), [fakePaper(2)]);
      expect(c.papers().length).toBe(1);
    });

    it('says when nothing matches, and keeps the other message without a search', async () => {
      const { el, type, answer } = await open([], 0);
      expect(el.textContent).toContain('No pending papers match these filters.');
      type('zzz');
      await typingDelay();
      await answer(url('zzz'), []);
      expect(el.textContent).toContain('No papers match your search');
      expect(el.textContent).not.toContain('match these filters');
    });

    it('sends nothing when the page is closed while typing', async () => {
      const { fixture, type } = await open();
      type('tour');
      fixture.destroy();
      await typingDelay();
      httpMock.expectNone(r => r.url.includes('q='));
    });
  });
});
