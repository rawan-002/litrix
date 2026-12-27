import { ComponentFixture, TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { KpisComponent } from './kpis.component';
import { environment } from '../../../../environments/environment';

const BASE = `${environment.apiBaseUrl}/accreditation-kpis`;

const row = (department_id: number | null, name: string, extra = {}) => ({
  department_id, name, eligible_faculty: 10, published: 4, p09: 40, papers: 7, p10: 0.7,
  citations: 1234, p11: 123.4, published_outside_faculty: 0, all_official_papers: 9, ...extra,
});
const history = (department_id: number | null, name: string, outside: number) => ({
  department_id, name, values: [
    { year: 2025, p09: 120, p10: 1.5, published_outside_faculty: outside },
    { year: 2026, p09: 40, p10: 0.7, published_outside_faculty: 0 },
  ],
});
const summary = (extra = {}) => ({
  year: 2026, years: [2026, 2025, 2024], history_years: [2025, 2026],
  rows: [row(1, 'Computer Science'), row(null, 'College total')],
  history: [history(1, 'Computer Science', 2), history(null, 'College total', 0)],
  unknown_rank: [], pg12: 'Not available yet: needs the student list', how_calculated: ['Citations are as of today.'],
  ...extra,
});
const paper = (id: number, link: string | null = null) => ({
  paper_id: id, title: `Paper ${id}`, doi: null, year: 2026, journal: null, link, citations: 3,
  authors: [{ name: 'Hana Head', litrix_id: 'Lit-000001', counted: true }],
});

describe('KpisComponent', () => {
  let fixture: ComponentFixture<KpisComponent>;
  let http: HttpTestingController;
  const text = () => (fixture.nativeElement as HTMLElement).textContent!.replace(/\s+/g, ' ');

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [KpisComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    fixture = TestBed.createComponent(KpisComponent);
    http = TestBed.inject(HttpTestingController);
    fixture.detectChanges();
  });
  afterEach(() => http.verify());

  function start(extra = {}) {
    http.expectOne(`${BASE}/`).flush(summary(extra));
    fixture.detectChanges();
  }
  function openList(kpi: 'p09' | 'p10' | 'p11' | 'all', body: object) {
    fixture.componentInstance.openList(kpi, fixture.componentInstance.data()!.rows[0]);
    http.expectOne(`${BASE}/list/?kpi=${kpi}&year=2026&department_id=1`).flush(body);
    fixture.detectChanges();
  }

  it('shows loading, then the numbers of the year the server chose', () => {
    expect(text()).toContain('Loading…');
    start();
    expect(text()).toContain('College total');
    expect(text()).toContain('1,234');
    expect(text()).toContain('All official papers in 2026');
    expect(text()).toContain('Not available yet: needs the student list');
    expect(fixture.nativeElement.querySelector('select').value).toBe('2026');
  });

  it('marks old values that include people outside the faculty list, and never cuts them to 100', () => {
    start();
    expect(text()).toContain('120.0%*');
    expect(text()).toContain('1.50*');
    expect(text()).toContain("* Includes people who are not in today's faculty list of this department.");
  });

  it('has no footnote when nothing is marked', () => {
    start({ history: [history(1, 'Computer Science', 0)] });
    expect(text()).not.toContain('* Includes people');
  });

  it('names the faculty with an unknown rank', () => {
    start({ unknown_rank: [{ user_id: 5, litrix_id: null, name: 'Una Unknown', rank: null, departments: ['Computer Science'] }] });
    expect(text()).toContain('Una Unknown · No rank · Computer Science');
  });

  it('a slow answer for a year that is no longer selected is dropped', () => {
    start();
    fixture.componentInstance.load(2025);
    const slow = http.expectOne(`${BASE}/?year=2025`);
    fixture.componentInstance.load(2024);
    expect(slow.cancelled).toBe(true);
    http.expectOne(`${BASE}/?year=2024`).flush(summary({ year: 2024 }));
    expect(fixture.componentInstance.year()).toBe(2024);
  });

  it('shows an error and tries again', () => {
    http.expectOne(`${BASE}/`).flush({ error: 'Forbidden' }, { status: 403, statusText: 'Forbidden' });
    fixture.detectChanges();
    expect(text()).toContain('Forbidden');
    (Array.from(fixture.nativeElement.querySelectorAll('button')) as HTMLButtonElement[])
      .find(b => b.textContent!.includes('Try again'))!.click();
    start();
    expect(text()).toContain('Computer Science');
  });

  it('shows an empty state without departments', () => {
    start({ rows: [row(null, 'College total')], history: [] });
    expect(text()).toContain('No departments yet.');
  });

  it('a click on the college total asks for the college list', () => {
    start();
    (fixture.nativeElement.querySelector('table tbody tr:last-child button') as HTMLButtonElement).click();
    http.expectOne(`${BASE}/list/?kpi=p09&year=2026`).flush({ published: [], not_published: [] });
    fixture.detectChanges();
    expect(text()).toContain('Published (0)');
  });

  it('P-09 list: who published, who did not, and who is not in the faculty list', () => {
    start();
    const person = { user_id: 1, litrix_id: null, name: 'Hana Head', rank: 'Professor', departments: ['AI'], papers: 2, in_faculty_list: false };
    openList('p09', { published: [person], not_published: [{ ...person, user_id: 2, name: 'Omar Other', papers: 0, in_faculty_list: true }] });
    expect(text()).toContain('Published (1)');
    expect(text()).toContain('Did not publish (1)');
    expect(text().split("Not in today's faculty list").length).toBe(2);
  });

  it('paper list: 100 at a time, and Escape closes it', () => {
    start();
    openList('p10', { papers: Array.from({ length: 150 }, (_, i) => paper(i + 1, 'https://doi.org/10.1/x')) });
    const links = () => fixture.nativeElement.querySelectorAll('[role=dialog] a[target=_blank]').length;
    expect(links()).toBe(100);
    fixture.componentInstance.showMore();
    fixture.detectChanges();
    expect(links()).toBe(150);
    expect(text()).toContain('College authors: Hana Head');
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[role=dialog]')).toBeNull();
  });

  it('export error is shown and the button works again', () => {
    start();
    fixture.componentInstance.exportExcel();
    http.expectOne(`${BASE}/export/?year=2026`).flush(new Blob(), { status: 500, statusText: 'Error' });
    fixture.detectChanges();
    expect(text()).toContain('Could not create the Excel file.');
    expect(fixture.componentInstance.exporting()).toBe(false);
  });
});
