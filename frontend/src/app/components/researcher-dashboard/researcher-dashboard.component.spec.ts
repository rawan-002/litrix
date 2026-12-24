import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { ResearcherDashboardComponent } from './researcher-dashboard.component';

const paper = (paper_id: number, title: string, quartile: string | null) =>
  ({ paper_id, title, quartile, pub_year: 2025, citations: 1, venue_type: 'Journal', affiliation_verified: true });

describe('ResearcherDashboardComponent quartile chart', () => {
  it('opens the unranked papers when the Unranked segment is clicked', async () => {
    TestBed.configureTestingModule({
      imports: [ResearcherDashboardComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    const fixture = TestBed.createComponent(ResearcherDashboardComponent);
    fixture.componentRef.setInput('litrixId', 'Lit-1');
    fixture.detectChanges();
    TestBed.inject(HttpTestingController).expectOne(r => r.url.includes('/profile')).flush({
      identity: { user_id: 1, litrix_id: 'Lit-1', full_name_en: 'Test Person' },
      stats: {}, citations_by_year: [], coauthors: [],
      papers: [paper(1, 'Ranked paper', 'Q1'), paper(2, 'Paper without a quartile', null)],
    });
    fixture.detectChanges();
    expect(fixture.componentInstance.quartileChart()!.slices.map(s => s.label)).toEqual(['Q1', 'Unranked']);
    const el: HTMLElement = fixture.nativeElement;
    el.querySelectorAll('circle.cursor-pointer')[1].dispatchEvent(new MouseEvent('click', { bubbles: true }));
    fixture.detectChanges();
    await fixture.whenStable();  // the select gets its value asynchronously
    const modal = el.querySelector('.fixed.inset-0')!;
    expect(modal.textContent).toContain('Paper without a quartile');
    expect(modal.textContent).not.toContain('Ranked paper');
    expect(modal.querySelector('select')!.selectedOptions[0].textContent).toBe('Unranked');
    expect(modal.querySelector('li')!.textContent).toContain('Unranked');
    expect(modal.textContent).not.toContain('Unindexed');
  });
});
