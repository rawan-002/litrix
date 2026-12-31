import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { AuthService, AuthUser } from '../../core/services/auth.service';
import { ResearcherProfileComponent } from './researcher-profile.component';

const paper = (paper_id: number, title: string, affiliation_verified: boolean | null, citations: number) =>
  ({ paper_id, title, affiliation_verified, citations, pub_year: 2025, venue_type: 'Journal', quartile: null });

describe('ResearcherProfileComponent affiliation', () => {
  function open(user_type: string, papers: object[]) {
    localStorage.removeItem('litrix.albahaOnly');
    TestBed.configureTestingModule({
      imports: [ResearcherProfileComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    TestBed.inject(AuthService).user.set({ user_type } as AuthUser);
    const fixture = TestBed.createComponent(ResearcherProfileComponent);
    fixture.componentRef.setInput('overrideLitrixId', 'Lit-1');
    fixture.detectChanges();
    TestBed.inject(HttpTestingController).expectOne(r => r.url.includes('/profile')).flush({
      identity: { user_id: 1, litrix_id: 'Lit-1', full_name_en: 'Test Person' },
      stats: {}, citations_by_year: [], coauthors: [], papers,
    });
    fixture.detectChanges();
    return { page: fixture.componentInstance, text: () => fixture.nativeElement.textContent as string };
  }

  it('lists a paper that is not checked yet with its badge and does not count it', () => {
    const { page, text } = open('Researcher', [paper(1, 'Confirmed one', true, 5), paper(2, 'Pending one', null, 9)]);
    expect(text()).toContain('Confirmed one');
    expect(text()).toContain('Pending one');
    expect(text()).toContain('Unverified (pending review)');
    expect([page.kpiPublications(), page.kpiCitations()]).toEqual([1, 5]);
    expect(page.hiddenCount()).toBe(0);
  });

  it('hides a paper of another university from an Admin only while the switch is on', () => {
    const { page, text } = open('Admin', [paper(1, 'Confirmed one', true, 5), paper(3, 'Foreign one', false, 7)]);
    expect(text()).not.toContain('Foreign one');
    expect(page.hiddenCount()).toBe(1);
    page['affiliation'].toggle();
    expect(page.kpiPublications()).toBe(2);
    localStorage.removeItem('litrix.albahaOnly');
  });
});
