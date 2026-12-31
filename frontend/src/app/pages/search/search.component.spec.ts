import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { AffiliationService } from '../../core/services/affiliation.service';
import { AuthService, AuthUser } from '../../core/services/auth.service';
import { SearchComponent } from './search.component';

const WOS = { indexes: ['SCIE', 'SSCI'], url: 'https://www.webofscience.com/wos/woscc/full-record/WOS:1' };

function paper(paper_id: number, extra: object = {}) {
  return { paper_id, title: `Paper ${paper_id}`, pub_year: 2025, citations: 0, ...extra };
}

describe('SearchComponent month filter', () => {
  let http: HttpTestingController;
  let fixture: ReturnType<typeof TestBed.createComponent<SearchComponent>>;

  const settle = async () => {
    fixture.detectChanges();
    await new Promise(r => setTimeout(r, 300));   // the 250 ms typing delay
  };
  const requests = () => http.match(r => r.url.endsWith('/search/'));
  const answer = (papers: object[], extra: object = {}) =>
    ({ profiles: [], papers, papers_has_more: false, has_full_access: true, ...extra });

  beforeEach(async () => {
    TestBed.configureTestingModule({
      imports: [SearchComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(SearchComponent);
    fixture.detectChanges();
    fixture.componentInstance.onInput('zebra');
    await settle();
  });

  afterEach(() => http.verify());

  it('sends no month parameters until a year is chosen', () => {
    const [req] = requests();
    expect(req.request.params.has('from')).toBe(false);
    expect(req.request.params.has('to')).toBe(false);
  });

  it('searches again for the same text when only the range changes, and says what was left out', async () => {
    requests()[0].flush(answer([paper(1)]));
    const [from, to] = fixture.componentInstance.rangeEnds;
    from.year.set(2025);
    from.month.set(3);
    to.year.set(2025);
    await settle();
    const [req] = requests();
    expect(req.request.params.get('from')).toBe('2025-03');
    expect(req.request.params.get('to')).toBe('2025-12');
    req.flush(answer([paper(1)], { month_unknown_count: 4 }));
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toMatch(/4 papers were left out because\s+their month is unknown/);

    fixture.componentInstance.clearMonths();
    await settle();
    const [plain] = requests();
    expect(plain.request.params.has('from')).toBe(false);
    plain.flush(answer([paper(1)]));
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).not.toContain('left out');
  });

  it('does not search a reversed range', async () => {
    requests()[0].flush(answer([paper(1)]));
    const [from, to] = fixture.componentInstance.rangeEnds;
    from.year.set(2025);
    to.year.set(2024);
    await settle();
    expect(requests().length).toBe(0);
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('must not be after');
  });

  it('shows the date and the badge, and nothing for a paper without a record', () => {
    requests()[0].flush(answer([paper(1, { pub_date_display: '8 Dec 2025', wos: WOS }), paper(2, { wos: null })]));
    fixture.detectChanges();
    const [first, second] = fixture.nativeElement.querySelectorAll('ul > li');
    expect(first.textContent).toContain('8 Dec 2025');
    const link: HTMLAnchorElement = first.querySelector('a');
    expect(link.textContent).toBe('Web of Science · SCIE, SSCI');
    expect(link.href).toBe(WOS.url);
    expect(link.closest('button')).toBeNull();
    expect(second.textContent).not.toContain('Web of Science');
    expect(second.textContent.toLowerCase()).not.toContain('not indexed');
  });
});

describe('SearchComponent tabs', () => {
  let http: HttpTestingController;
  let fixture: ReturnType<typeof TestBed.createComponent<SearchComponent>>;
  const profile = { user_id: 1, litrix_id: 'Lit-000001', full_name_ar: null, full_name_en: 'Test Person', user_type: 'Researcher', department_name: null, papers: 3, photo_url: null };

  async function type(text: string, counts?: object, extra: object = {}) {
    fixture.componentInstance.onInput(text);
    await settle();
    answer(counts, extra);
  }
  const settle = async () => {
    fixture.detectChanges();
    await new Promise(r => setTimeout(r, 300));
  };
  function answer(counts?: object, extra: object = {}) {
    http.expectOne(r => r.url.endsWith('/search/')).flush(
      { profiles: [], papers: [], papers_has_more: false, has_full_access: true, counts, ...extra });
    fixture.detectChanges();
  }
  const text = () => (fixture.nativeElement as HTMLElement).textContent!.replace(/\s+/g, ' ');
  const tabs = () => [...(fixture.nativeElement as HTMLElement).querySelectorAll('.border-b.border-ink-100 > button')]
    .map(b => b.textContent!.trim().replace(/\s+/g, ' '));

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [SearchComponent], providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(SearchComponent);
    fixture.detectChanges();
  });

  it('opens the first tab with results and shows the count on every tab', async () => {
    await type('person', { publications: 0, books: 0, researchers: 12 }, { profiles: [profile] });
    expect(fixture.componentInstance.activeTab()).toBe('researchers');
    expect(tabs()).toEqual(['Publications 0', 'Books 0', 'Researchers 12']);
    expect(text()).toContain('Test Person');
    expect(text()).toContain('The first 1 of 12 researchers');
    expect(text()).not.toContain('No matches');
  });

  it('keeps the open tab when it has results', async () => {
    fixture.componentInstance.setTab('researchers');
    await type('person', { publications: 5, books: 0, researchers: 1 }, { profiles: [profile] });
    expect(fixture.componentInstance.activeTab()).toBe('researchers');
  });

  it('says which papers the number on a researcher card counts', async () => {
    TestBed.inject(AuthService).user.set({ user_type: 'Admin' } as AuthUser);
    fixture.componentInstance.setTab('researchers');
    expect(fixture.componentInstance.albahaOnly()).toBe(true);
    await type('person', { publications: 0, books: 0, researchers: 1 }, { profiles: [{ ...profile, papers: 171 }] });
    expect(text()).toContain('171 Al-Baha papers');
    TestBed.inject(AffiliationService).toggle();
    await settle();
    expect(text()).toContain('171 Al-Baha papers');         // until the new number is here
    answer({ publications: 0, books: 0, researchers: 1 }, { profiles: [{ ...profile, papers: 304 }] });
    TestBed.inject(AffiliationService).toggle();            // the choice is stored: leave the default
    expect(text()).toContain('304 papers');
    expect(text()).not.toContain('Al-Baha papers');
  });

  it('says where the results are when a tab opened by hand is empty', async () => {
    await type('person', { publications: 5, books: 0, researchers: 1 }, { papers: [paper(1)] });
    fixture.componentInstance.setTab('books');
    await settle();
    expect(text()).toContain('Loading…');                   // not the papers of the other tab
    expect(text()).not.toContain('Paper 1');
    answer({ publications: 5, books: 0, researchers: 1 });
    expect(fixture.componentInstance.activeTab()).toBe('books');
    expect(text()).toContain('There are results in: Publications (5) Researchers (1)');
    [...fixture.nativeElement.querySelectorAll('button')].find((b: HTMLElement) => b.textContent!.trim() === 'Researchers (1)')!.click();
    expect(fixture.componentInstance.activeTab()).toBe('researchers');
  });

  it('offers the whole tab when only its sub-filter is empty', async () => {
    fixture.componentInstance.setPubType('Conference');
    await type('person', { publications: 5, books: 0, researchers: 0 });
    expect(text()).toContain('All publications (5)');
  });

  it('works with a server that does not send the counts yet', async () => {
    await type('person', undefined, { papers: [paper(1)] });
    expect(tabs()).toEqual(['Publications', 'Books', 'Researchers']);
    expect(text()).toContain('Paper 1');
  });
});
