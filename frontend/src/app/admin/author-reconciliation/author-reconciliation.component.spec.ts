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
    http.expectOne(`${BASE}/?status=PENDING`).flush({ items, nextCursor: null });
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
    http.expectOne(`${BASE}/?status=REJECTED`).flush({
      items: [item({ reviewId: null, authorLinkId: 77, status: 'UNLINKED' }), item({ reviewId: 3, status: 'REJECTED' })],
      nextCursor: null,
    });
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

describe('AuthorReconciliationComponent paging', () => {
  let http: HttpTestingController;
  let observers: FakeObserver[];

  class FakeObserver {
    active = true;
    constructor(private readonly callback: (e: { isIntersecting: boolean }[]) => void) { observers.push(this); }
    observe() {}
    disconnect() { this.active = false; }
    reach(isIntersecting = true) { this.callback([{ isIntersecting }]); }
  }

  const live = () => observers.filter((o) => o.active);
  const range = (from: number, n: number) => Array.from({ length: n }, (_, i) => item({ reviewId: from - i }));
  const page = (cursor: string, status = 'PENDING') => `${BASE}/?status=${status}&cursor=${cursor}`;

  beforeEach(() => {
    observers = [];
    vi.stubGlobal('IntersectionObserver', FakeObserver);
    TestBed.configureTestingModule({
      imports: [AuthorReconciliationComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    http.verify();
  });

  async function open(items: ReviewItem[], nextCursor: string | null) {
    const fixture = TestBed.createComponent(AuthorReconciliationComponent);
    http.expectOne(`${BASE}/?status=PENDING`).flush({ items, nextCursor });
    const settle = async () => { await fixture.whenStable(); fixture.detectChanges(); await fixture.whenStable(); };
    await settle();
    const root = fixture.nativeElement as HTMLElement;
    return {
      fixture, settle, page: fixture.componentInstance,
      ids: () => fixture.componentInstance.items().map((i) => i.reviewId),
      text: () => root.textContent ?? '',
      more: () => Array.from(root.querySelectorAll('button')).find((b) => /Load more|Loading|Try again|End of list/.test(b.textContent ?? '')),
    };
  }

  it('shows the first page only, with no button when it is the last', async () => {
    const t = await open(range(20, 20), null);
    expect(t.ids().length).toBe(20);
    expect(t.more()).toBeUndefined();
    expect(live().length).toBe(0);
  });

  it('loads the next page near the end of the list, once, and never repeats an item', async () => {
    const t = await open(range(40, 20), 'q-21');
    live()[0].reach(false);
    http.expectNone(page('q-21'));
    const observer = live()[0];
    observer.reach();
    observer.reach();
    void t.page.loadMore();
    http.expectOne(page('q-21')).flush({ items: range(21, 20), nextCursor: 'q-2' }); // 21 again
    await t.settle();
    expect(t.ids()).toEqual(Array.from({ length: 39 }, (_, i) => 40 - i));
    expect(observer.active).toBe(false);

    expect(live().length).toBe(1); // watching the new end of the list
    live()[0].reach();
    http.expectOne(page('q-2')).flush({ items: range(1, 1), nextCursor: null });
    await t.settle();
    expect(t.ids().length).toBe(40);
    expect(live().length).toBe(0);
  });

  it('works with the button alone and keeps the focus on it', async () => {
    vi.stubGlobal('IntersectionObserver', undefined);
    const t = await open(range(40, 20), 'q-21');
    document.body.appendChild(t.fixture.nativeElement);
    const button = t.more()!;
    button.focus();
    button.click();
    await t.settle();
    button.click(); // still loading
    http.expectOne(page('q-21')).flush({ items: range(20, 20), nextCursor: null });
    await t.settle();
    expect(t.ids().length).toBe(40);
    expect(t.more()).toBe(button);
    expect(button.textContent).toContain('End of list');
    expect(document.activeElement).toBe(button);
    button.click();
    http.expectNone(() => true);
  });

  it('ignores a late page after the tab has changed', async () => {
    const t = await open(range(40, 20), 'q-21');
    live()[0].reach();
    const late = http.expectOne(page('q-21'));
    t.page.selectTab('SKIPPED');
    http.expectOne(`${BASE}/?status=SKIPPED`).flush({ items: range(90, 20), nextCursor: 'q-71' });
    await t.settle();
    late.flush({ items: range(20, 20), nextCursor: 'q-1' });
    await t.settle();
    expect(t.ids()).toEqual(range(90, 20).map((i) => i.reviewId));
    expect(t.page.nextCursor()).toBe('q-71');
    live()[0].reach();
    http.expectOne(page('q-71', 'SKIPPED')).flush({ items: [], nextCursor: null });
    await t.settle();
  });

  it('keeps the list when a further page fails and tries again only on request', async () => {
    const t = await open(range(40, 20), 'q-21');
    live()[0].reach();
    http.expectOne(page('q-21')).flush(null, { status: 500, statusText: 'Error' });
    await t.settle();
    expect(t.ids().length).toBe(20);
    expect(t.text()).toContain('More papers could not be loaded.');
    expect(live().length).toBe(0);
    http.expectNone(() => true);

    expect(t.more()!.textContent).toContain('Try again');
    t.more()!.click();
    http.expectOne(page('q-21')).flush({ items: range(20, 20), nextCursor: null });
    await t.settle();
    expect(t.ids().length).toBe(40);
    expect(t.text()).not.toContain('could not be loaded');
  });

  it('fetches the next page when decisions leave fewer than 5 items', async () => {
    const t = await open(range(40, 6), 'q-35');
    async function reject(id: number) {
      void t.page.decide(t.page.items()[0], 'REJECTED');
      http.expectOne(`${BASE}/${id}/decide/`).flush({ verification: null, paperExcluded: false });
      await t.settle();
    }
    await reject(40);
    http.expectNone(page('q-35')); // 5 left
    await reject(39);
    const next = http.expectOne(page('q-35'));
    for (const id of [38, 37, 36, 35]) await reject(id);
    expect(t.ids()).toEqual([]);
    expect(t.text()).not.toContain('Nothing to review.');
    next.flush({ items: [item({ reviewId: 38 }), item({ reviewId: 34 })], nextCursor: 'q-34' }); // 38 was decided
    await t.settle();
    expect(t.ids()).toEqual([34]);
    http.expectOne(page('q-34')).flush({ items: [], nextCursor: null }); // still fewer than 5
    await t.settle();
    await reject(34);
    expect(t.text()).toContain('Nothing to review.');
  });

  it('disconnects the observer when the page is left', async () => {
    const t = await open(range(40, 20), 'q-21');
    expect(live().length).toBe(1);
    t.fixture.destroy();
    expect(live().length).toBe(0);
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
