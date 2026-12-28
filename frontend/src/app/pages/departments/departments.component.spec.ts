import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { DepartmentsComponent } from './departments.component';

const card = (department_id: number, total_papers: number) => ({
  department_id, department_name: `Department ${department_id}`, total_researchers: 3, total_papers, total_citations: 7,
  total_q1_papers: 0, avg_h_index: 1,
});

describe('DepartmentsComponent totals', () => {
  function open(cards: object[]) {
    TestBed.configureTestingModule({
      imports: [DepartmentsComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    const http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(DepartmentsComponent);
    fixture.detectChanges();
    http.expectOne(r => r.url.endsWith('/departments/')).flush(cards);
    fixture.detectChanges();
    const overview = http.expectOne(r => r.url.endsWith('/stats/overview/'));
    const totals = () => [...(fixture.nativeElement as HTMLElement).querySelectorAll('.md\\:grid-cols-4 .text-2xl')]
      .map(e => e.textContent!.trim());
    return { fixture, overview, totals };
  }

  it('never adds up the cards: a shared paper would count twice', () => {
    const { fixture, overview, totals } = open([card(1, 10), card(2, 5)]);
    expect(totals()).toEqual(['2', '-', '-', '-']);
    overview.flush({ focus_years: [2011, 2012], totals: { researchers: 5, papers: 12, citations: 1300 } });
    fixture.detectChanges();
    expect(totals()).toEqual(['2', '5', '12', '1,300']);
    expect(fixture.nativeElement.textContent).toContain('by department, 2011-2012.');
  });

  it('uses the card of a single department', () => {
    const { totals } = open([card(1, 10)]);
    expect(totals()).toEqual(['1', '3', '10', '7']);
  });
});
