import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { Router, UrlTree, provideRouter } from '@angular/router';
import { AuthorReconciliationComponent, ReviewItem } from './author-reconciliation.component';
import { adminGuard } from '../../core/guards/auth.guard';
import { AuthService } from '../../core/services/auth.service';
import { environment } from '../../../environments/environment';

const BASE = `${environment.apiBaseUrl}/admin/author-review-queue`;

function item(over: Partial<ReviewItem> = {}): ReviewItem {
  return {
    reviewId: 1, authorLinkId: null, paperId: 10, paperTitle: 'A Paper', doi: '10.1/x', pubYear: 2026,
    scrapedName: 'S. Harbi', scrapedAffiliation: 'Al-Baha University', hasAuthorList: true,
    suggestedUserId: 5, suggestedName: 'Sami Harbi', suggestedDepartment: 'Computer Science',
    reason: 'Only the name agrees', excludedAsWrongAuthor: false, status: 'PENDING', ...over,
  };
}

describe('AuthorReconciliationComponent', () => {
  let http: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [AuthorReconciliationComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => http.verify());

  async function open(...items: ReviewItem[]) {
    const fixture = TestBed.createComponent(AuthorReconciliationComponent);
    http.expectOne(`${BASE}/?status=PENDING&limit=200`).flush(items);
    await fixture.whenStable();
    fixture.detectChanges();
    const settle = async () => { await fixture.whenStable(); fixture.detectChanges(); };
    return { fixture, settle, text: () => (fixture.nativeElement as HTMLElement).textContent ?? '' };
  }

  function press(key: string, target: EventTarget = document.body, init: KeyboardEventInit = {}) {
    target.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, ...init }));
  }

  it('shows the evidence, the DOI link and the reason', async () => {
    const { fixture, text } = await open(item({ excludedAsWrongAuthor: true }));
    for (const part of ['A Paper', '2026', 'S. Harbi', 'Al-Baha University', 'Sami Harbi', 'Only the name agrees',
                        'Excluded as wrong author']) {
      expect(text()).toContain(part);
    }
    expect(fixture.nativeElement.querySelector('a').href).toBe('https://doi.org/10.1/x');
  });

  it('never shows a printed name when the source has no author list', async () => {
    const { text } = await open(item({ hasAuthorList: false, scrapedName: null, scrapedAffiliation: null }));
    expect(text()).toContain('No author list in the source');
    expect(text()).not.toContain('No printed address');
  });

  it('confirms, removes the item and tells when the paper still needs a manual review', async () => {
    const { fixture, settle, text } = await open(item(), item({ reviewId: 2, paperTitle: 'Next Paper' }));
    fixture.nativeElement.querySelector('li button').click();
    const req = http.expectOne(`${BASE}/1/decide/`);
    expect(req.request.body).toEqual({ decision: 'CONFIRMED' });
    req.flush({ verification: 'needs_manual_review', paperExcluded: false });
    await settle();
    expect(text()).toContain('needs a manual review');
    expect(fixture.componentInstance.items().map((i) => i.reviewId)).toEqual([2]);
  });

  it('cannot confirm without a suggested member', async () => {
    const { fixture } = await open(item({ suggestedUserId: null, suggestedName: null }));
    expect(fixture.nativeElement.querySelector('li button').disabled).toBe(true);
    press('c');
    http.expectNone(`${BASE}/1/decide/`);
  });

  it('keeps the item and shows an error when the decision fails', async () => {
    const { fixture, settle, text } = await open(item());
    void fixture.componentInstance.decide(item(), 'REJECTED');
    http.expectOne(`${BASE}/1/decide/`).flush({ error: 'already_decided' }, { status: 409, statusText: 'Conflict' });
    await settle();
    expect(text()).toContain('already decided');
    expect(fixture.componentInstance.items().length).toBe(1);
  });

  it('links a member again from the Rejected tab', async () => {
    const { fixture, settle, text } = await open(item());
    fixture.componentInstance.selectTab('REJECTED');
    http.expectOne(`${BASE}/?status=REJECTED&limit=200`)
      .flush([item({ reviewId: null, authorLinkId: 77, status: 'UNLINKED' }), item({ reviewId: 3, status: 'REJECTED' })]);
    await settle();
    expect(text()).toContain('Unlinked member');
    press('c'); // shortcuts belong to the Pending tab
    fixture.nativeElement.querySelector('li button').click();
    http.expectOne(`${BASE}/unlinked/77/confirm/`).flush({ verification: 'will_verify', paperExcluded: false });
    await settle();
  });

  it('uses C, R and S, but not while typing, with a modifier or after leaving the page', async () => {
    const { fixture, settle } = await open(item(), item({ reviewId: 2 }));
    for (const tag of ['input', 'textarea', 'select']) {
      const field = document.body.appendChild(document.createElement(tag));
      press('c', field);
      field.remove();
    }
    press('c', document.body, { ctrlKey: true });
    http.expectNone(() => true);

    press('S');
    const req = http.expectOne(`${BASE}/1/decide/`);
    expect(req.request.body).toEqual({ decision: 'SKIPPED' });
    press('r'); // ignored while a decision is being saved
    req.flush({ verification: null, paperExcluded: false });
    await settle();

    fixture.destroy();
    press('c');
    http.expectNone(() => true);
  });
});

describe('adminGuard', () => {
  function run(userType: string | null) {
    TestBed.configureTestingModule({
      providers: [provideRouter([]), {
        provide: AuthService,
        useValue: { isAuthenticated: () => userType !== null, user: () => ({ user_type: userType }), hasAnyPermission: () => true },
      }],
    });
    const result = TestBed.runInInjectionContext(() => adminGuard({} as never, { url: '/x' } as never));
    return result instanceof UrlTree ? TestBed.inject(Router).serializeUrl(result) : result;
  }

  it('lets only user_type Admin in, whatever the permissions say', () => {
    expect(run('Admin')).toBe(true);
    TestBed.resetTestingModule();
    expect(run('Dean')).toBe('/forbidden');
    TestBed.resetTestingModule();
    expect(run(null)).toBe('/welcome');
  });
});
