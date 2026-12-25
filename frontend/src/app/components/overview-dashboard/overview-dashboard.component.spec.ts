import { ComponentFixture, TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { AuthService } from '../../core/services/auth.service';
import { OverviewDashboardComponent } from './overview-dashboard.component';

const NONE = { SCIE: 0, SSCI: 0, AHCI: 0, ESCI: 0, CPCI: 0, BKCI: 0 };
const DEPT = {
  department_id: 5, department_name: 'Computer Science', total_researchers: 4, active_researchers: 3,
  total_papers: 40, total_q1_papers: 5, total_scopus_papers: 20, total_isi_papers: 17,
  wos_breakdown: { ...NONE, SCIE: 12, ESCI: 6 }, by_year: [{ year: 2025, papers: 40, citations: 9 }],
};
const PAYLOAD = {
  focus_years: [2025], top_researchers: [], top_papers: [], departments: [DEPT],
  totals: {
    researchers: 9, active_researchers: 8, papers: 1000, citations: 70, q1_papers: 100, q2_papers: 0, q3_papers: 0,
    q4_papers: 0, scopus_papers: 500, isi_papers: 614, avg_h_index: 3,
    wos_breakdown: { ...NONE, SCIE: 1362, SSCI: 33, ESCI: 88, CPCI: 134, AHCI: 1 },
  },
};

describe('OverviewDashboardComponent Web of Science', () => {
  let http: HttpTestingController;

  function open(payload: object = PAYLOAD) {
    TestBed.configureTestingModule({
      imports: [OverviewDashboardComponent],
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
        { provide: AuthService, useValue: { hasPermission: () => true, user: () => null } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(OverviewDashboardComponent);
    fixture.detectChanges();
    http.match(r => r.url.endsWith('/stats/overview/')).filter(r => !r.cancelled).forEach(r => r.flush(payload));
    fixture.detectChanges();
    return fixture;
  }

  const breakdowns = (el: HTMLElement) =>
    [...el.querySelectorAll('app-wos-breakdown')].map(b => [...b.querySelectorAll('span')].map(s => s.textContent));

  it('shows the college total with the indexes that have papers', () => {
    const el: HTMLElement = open().nativeElement;
    expect(el.textContent).toContain('614');
    expect(breakdowns(el)).toEqual([['SCIE 1,362', 'SSCI 33', 'ESCI 88', 'CPCI 134', 'AHCI 1']]);
    expect(el.textContent).not.toMatch(/\bISI\b|[Uu]nindexed/);
  });

  it('shows the department count in both cards when a department is selected', () => {
    const fixture = open();
    fixture.componentInstance.selectedDeptId.set(5);
    fixture.detectChanges();
    expect(breakdowns(fixture.nativeElement)).toEqual([['SCIE 12', 'ESCI 6'], ['SCIE 12', 'ESCI 6']]);
    expect(fixture.nativeElement.textContent).toContain('17');
  });

  it('works with a server that does not send the breakdown yet', () => {
    const el: HTMLElement = open({ ...PAYLOAD, totals: { ...PAYLOAD.totals, wos_breakdown: undefined } }).nativeElement;
    expect(breakdowns(el)).toEqual([[]]);
  });

  it('opens the unranked papers when the Unranked segment is clicked', async () => {
    const fixture = open();
    const el: HTMLElement = fixture.nativeElement;
    const slices = fixture.componentInstance.chartQuartile()!.slices.map(s => [s.label, s.value]);
    expect(slices).toEqual([['Q1', 100], ['Unranked', 900]]);
    const segments = el.querySelectorAll<SVGCircleElement>('circle.cursor-pointer[r="56"]');
    segments[1].dispatchEvent(new MouseEvent('click', { bubbles: true }));
    fixture.detectChanges();
    const request = http.expectOne(r => r.url.endsWith('/stats/classified-papers/'));
    expect(request.request.params.get('tier')).toBe('Other');
    request.flush({ count: 1, papers: [{ paper_id: 1, title: 'A conference paper', pub_year: 2025, tier: 'Other', citations: 0 }] });
    fixture.detectChanges();
    await fixture.whenStable();  // the select gets its value asynchronously
    const modal = el.querySelector('.fixed.inset-0')!;
    expect(modal.textContent).toContain('A conference paper');
    expect(modal.querySelector('select')!.selectedOptions[0].textContent).toBe('Unranked');
    expect(modal.querySelector('li')!.textContent).toContain('Unranked');
    expect(modal.textContent).not.toContain('Unindexed');
  });
});

describe('OverviewDashboardComponent SCImago Ranked', () => {
  const RANKED = {
    ...PAYLOAD,
    totals: { ...PAYLOAD.totals, papers: 4000, q1_papers: 1200, q2_papers: 300, q3_papers: 0, q4_papers: 45 },
    departments: [{ ...DEPT, total_q1_papers: 5, total_q2_papers: 0, total_q3_papers: 3, total_q4_papers: 2 }],
  };
  const YEAR_2025 = {
    ...RANKED,
    totals: { ...RANKED.totals, papers: 50, q1_papers: 7, q2_papers: 0, q3_papers: 0, q4_papers: 4 },
    departments: [{ ...RANKED.departments[0], total_q1_papers: 0, total_q3_papers: 1 }],
  };
  let http: HttpTestingController;

  function flush(fixture: ComponentFixture<OverviewDashboardComponent>, payload: object) {
    http.match(r => r.url.endsWith('/stats/overview/')).filter(r => !r.cancelled).forEach(r => r.flush(payload));
    fixture.detectChanges();
  }

  function open() {
    TestBed.configureTestingModule({
      imports: [OverviewDashboardComponent],
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
        { provide: AuthService, useValue: { hasPermission: () => true, user: () => null } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(OverviewDashboardComponent);
    fixture.detectChanges();
    flush(fixture, RANKED);
    return fixture;
  }

  /** Number and breakdown of every SCImago Ranked card and tile on the page. */
  const ranked = (el: HTMLElement) =>
    [...el.querySelectorAll('app-quartile-breakdown')].map(b => ({
      title: b.parentElement!.getAttribute('title'),
      label: b.parentElement!.children[0].textContent!.trim(),
      total: b.parentElement!.children[1].textContent!.trim(),
      parts: [...b.querySelectorAll('span')].map(s => s.textContent),
    }));
  const card = (total: string, parts: string[]) =>
    ({ title: 'Journal papers with a SCImago quartile', label: 'SCImago Ranked', total, parts });

  function expectSameAsDonut(c: OverviewDashboardComponent) {
    const slices = c.chartQuartile()!.slices.filter(s => s.label !== 'Unranked');
    expect(c.scimagoRanked().total).toBe(slices.reduce((sum, s) => sum + s.value, 0));
    expect(Object.entries(c.scimagoRanked().quartiles).filter(([, n]) => n > 0))
      .toEqual(slices.map(s => [s.label, s.value]));
  }

  it('shows Q1+Q2+Q3+Q4 and leaves out a quartile with no papers', () => {
    const fixture = open();
    expect(ranked(fixture.nativeElement)).toEqual([card('1,545', ['Q1 1,200', 'Q2 300', 'Q4 45'])]);
    expectSameAsDonut(fixture.componentInstance);
  });

  it('follows the department filter in the card and in Department Focus', () => {
    const fixture = open();
    fixture.componentInstance.setDepartment(5);
    fixture.detectChanges();
    const expected = card('10', ['Q1 5', 'Q3 3', 'Q4 2']);
    expect(ranked(fixture.nativeElement)).toEqual([expected, expected]);
    expect(fixture.nativeElement.textContent).not.toContain('Scopus');
    expectSameAsDonut(fixture.componentInstance);
  });

  it('follows the year filter, alone and with a department', () => {
    const fixture = open();
    fixture.componentInstance.toggleYear(2025);
    flush(fixture, YEAR_2025);
    expect(ranked(fixture.nativeElement)).toEqual([card('11', ['Q1 7', 'Q4 4'])]);
    expectSameAsDonut(fixture.componentInstance);
    fixture.componentInstance.setDepartment(5);
    fixture.detectChanges();
    expect(ranked(fixture.nativeElement)[0]).toEqual(card('3', ['Q3 1', 'Q4 2']));
    expectSameAsDonut(fixture.componentInstance);
  });
});
