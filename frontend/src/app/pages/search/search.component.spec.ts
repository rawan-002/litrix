import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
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
