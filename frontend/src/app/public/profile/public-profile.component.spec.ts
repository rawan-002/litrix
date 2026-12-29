import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ActivatedRoute, convertToParamMap, provideRouter } from '@angular/router';
import { of } from 'rxjs';
import { PublicProfileComponent } from './public-profile.component';

const paper = (paper_id: number, citations: number, official?: boolean) => ({
  paper_id, title: `Paper ${paper_id}`, doi: null, pub_year: 2025, source: null, citations,
  journal_name: null, quartile: null, official,
});
const PROFILE = {
  user_id: 1, litrix_id: 'Lit-000001', full_name_en: 'Test Person', academic_rank: null, department_name: null,
  research_interests: [], coauthors: [], citations_by_year_chart: [],
  stats: { total_papers: 2, total_citations: 12, q1_papers: 1 },
  career: { total_papers: 304, total_citations: 10439 },
  papers: [paper(1, 10, true), paper(2, 2, true), paper(3, 900, false)],
};

describe('PublicProfileComponent', () => {
  let http: HttpTestingController;

  function open() {
    TestBed.configureTestingModule({
      imports: [PublicProfileComponent],
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
        { provide: ActivatedRoute, useValue: { paramMap: of(convertToParamMap({ tenantSlug: 'uni', litrixId: 'Lit-000001' })) } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PublicProfileComponent);
    fixture.detectChanges();
    const request = () => http.expectOne(r => r.url.endsWith('/public/uni/researchers/Lit-000001/profile/'));
    return { fixture, el: fixture.nativeElement as HTMLElement, request };
  }
  const titles = (el: HTMLElement) => [...el.querySelectorAll('li button')].map(b => b.textContent!.trim());
  const button = (el: HTMLElement, text: string) =>
    [...el.querySelectorAll('button')].find(b => b.textContent!.includes(text))!;

  it('has the Al-Baha numbers as the main ones and one line for the full career', () => {
    const { fixture, el, request } = open();
    request().flush(PROFILE);
    fixture.detectChanges();
    expect([...el.querySelectorAll('header .text-2xl.sm\\:text-3xl:not(h1)')].map(e => e.textContent!.trim()))
      .toEqual(['2', '12', '2', '1']);
    expect(el.textContent!.replace(/\s+/g, ' ')).toContain('Full career: 304 publications, 10,439 citations');
    expect(el.textContent).toContain('College of Computing and Information');
  });

  it('names a member without an English name by the Litrix ID, never in Arabic', () => {
    const { fixture, el, request } = open();
    const person = (litrix_id: string | null, name: string | null) =>
      ({ user_id: 1, litrix_id, name, photo_url: null, shared_papers: 1, is_albaha: !!litrix_id, has_profile: !!litrix_id });
    request().flush({
      ...PROFILE, litrix_id: 'Lit-000016', full_name_en: '', full_name_ar: 'اسم تجريبي',
      coauthors: [person('Lit-000017', null), person('Lit-000018', 'اسم آخر'), person('Lit-000019', 'Sami Sample'), person(null, 'X Outsider')],
    });
    fixture.detectChanges();
    expect(el.querySelector('h1')!.textContent!.trim()).toBe('Researcher Lit-000016');
    for (const name of ['Researcher Lit-000017', 'Researcher Lit-000018', 'Sami Sample', 'X Outsider']) {
      expect(el.textContent).toContain(name);
    }
    expect(el.textContent).not.toMatch(/[\u0600-\u06FF]/);
  });

  it('names an inactive co-author without a public profile, without a link', () => {
    const { fixture, el, request } = open();
    const person = (litrix_id: string, name: string, has_profile: boolean) =>
      ({ user_id: 1, litrix_id, name, photo_url: null, shared_papers: 1, is_albaha: true, has_profile });
    request().flush({ ...PROFILE, coauthors: [person('Lit-000017', 'Nora Example', false), person('Lit-000018', 'Sami Sample', true)] });
    fixture.detectChanges();
    expect(el.textContent).toContain('Nora Example');
    const links = [...el.querySelectorAll('a')].map(a => a.textContent!);
    expect(links.some(t => t.includes('Nora Example'))).toBe(false);
    expect(links.some(t => t.includes('Sami Sample'))).toBe(true);
  });

  it('lists the Al-Baha papers first and switches to all papers', () => {
    const { fixture, el, request } = open();
    request().flush(PROFILE);
    fixture.detectChanges();
    expect(titles(el)).toEqual(['Paper 1', 'Paper 2']);
    expect(button(el, 'Al-Baha papers (2)').getAttribute('aria-pressed')).toBe('true');
    button(el, 'All papers (3)').click();
    fixture.detectChanges();
    expect(titles(el)).toEqual(['Paper 1', 'Paper 2', 'Paper 3']);
  });

  it('works with a server that does not send the new fields yet', () => {
    const { fixture, el, request } = open();
    request().flush({ ...PROFILE, career: undefined, papers: [paper(1, 10), paper(2, 2)] });
    fixture.detectChanges();
    expect(titles(el)).toEqual(['Paper 1', 'Paper 2']);
    expect(el.textContent).not.toContain('Full career');
  });

  it('offers Try again when there is no answer', () => {
    const { fixture, el, request } = open();
    expect(el.querySelector('.animate-pulse')).not.toBeNull();
    request().error(new ProgressEvent('error'));
    fixture.detectChanges();
    expect(el.querySelector('.animate-pulse')).toBeNull();
    button(el, 'Try again').click();
    fixture.detectChanges();
    expect(el.querySelector('[role=alert]')).toBeNull();
    request().flush(PROFILE);
    fixture.detectChanges();
    expect(titles(el).length).toBe(2);
  });

  it('says that an unknown researcher was not found, without Try again', () => {
    const { fixture, el, request } = open();
    request().flush({}, { status: 404, statusText: 'Not Found' });
    fixture.detectChanges();
    expect(el.textContent).toContain('"Lit-000001" not found');
    expect(button(el, 'Try again')).toBeUndefined();
  });
});
