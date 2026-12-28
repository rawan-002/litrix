import { Component } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter, Router } from '@angular/router';
import { of } from 'rxjs';
import { AuthService } from '../../core/services/auth.service';
import { LayoutComponent } from './layout.component';

@Component({ template: '' })
class Page {}

const ALL = ['approve_registrations', 'manage_users', 'review_affiliation', 'approve_paper_submissions', 'manage_roles',
  'view_all_researchers', 'manage_campaigns', 'trigger_sync', 'view_audit_log'];

describe('LayoutComponent sidebar', () => {
  beforeEach(() => localStorage.removeItem('litrix_nav_open'));
  afterEach(() => localStorage.removeItem('litrix_nav_open'));

  async function open(permissions: string[], url = '/', user_type = 'Admin') {
    TestBed.resetTestingModule();
    TestBed.configureTestingModule({
      imports: [LayoutComponent],
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([{ path: '**', component: Page }]),
        { provide: AuthService, useValue: {
          hasPermission: (p: string) => permissions.includes(p), user: () => ({ user_type, email: 'a@example.com' }),
          role: () => user_type, fetchMe: () => of(null),
        } },
      ],
    });
    const router = TestBed.inject(Router);
    await router.navigateByUrl(url);
    const fixture = TestBed.createComponent(LayoutComponent);
    fixture.detectChanges();
    const el = fixture.nativeElement as HTMLElement;
    const groups = () => [...el.querySelectorAll<HTMLButtonElement>('nav > button')];
    return {
      fixture, el, router, http: TestBed.inject(HttpTestingController), groups,
      names: () => groups().map(b => b.querySelector('span')!.textContent),
      links: (group: string) => {
        const next = groups().find(b => b.textContent!.includes(group))!.nextElementSibling;
        return next?.tagName === 'UL' ? [...next.querySelectorAll('a span.flex-1')].map(a => a.textContent) : [];
      },
      toggle: (group: string) => { groups().find(b => b.textContent!.includes(group))!.click(); fixture.detectChanges(); },
    };
  }

  it('groups the admin links and keeps every one of them', async () => {
    const { names, links, toggle } = await open(ALL);
    expect(names()).toEqual(['Review', 'Data', 'Reports', 'People', 'System']);
    names().forEach(n => { expect(links(n!)).toEqual([]); toggle(n!); });
    expect(names().map(n => links(n!))).toEqual([
      ['Affiliation Review', 'Author Reconciliation', 'Duplicate Papers', 'Paper Submissions'],
      ['Add Paper', 'Web of Science import', 'Sync Control'],
      ['Accreditation KPIs', 'Research Reports'],
      ['Registrations', 'Users', 'Invitations', 'Roles & Permissions'],
      ['Audit Log'],
    ]);
  });

  it('shows only the links the person may open', async () => {
    const { names, toggle, links } = await open(['approve_paper_submissions', 'view_dept_researchers'], '/', 'HoD');
    expect(names()).toEqual(['Review', 'Reports']);
    toggle('Review');
    expect(links('Review')).toEqual(['Paper Submissions']);
    expect((await open([], '/', 'Researcher')).names()).toEqual([]);
  });

  it('remembers the open groups', async () => {
    (await open(ALL)).toggle('People');
    const again = await open(ALL);
    expect(again.links('People').length).toBe(4);
    again.toggle('People');
    expect((await open(ALL)).links('People')).toEqual([]);
  });

  it('always shows the group of the open page, also for a page below the link', async () => {
    const { links, toggle, router, fixture } = await open(ALL, '/admin/duplicate-papers/approvals/7?x=1');
    toggle('Review');
    expect(links('Review').length).toBe(4);
    await router.navigateByUrl('/admin/users');
    fixture.detectChanges();
    expect(links('Review')).toEqual([]);
    expect(links('People').length).toBe(4);
  });

  it('shows what is waiting, on the closed group and on the links', async () => {
    const { http, fixture, groups, toggle, el } = await open(ALL);
    http.expectOne(r => r.url.includes('/affiliation-review/papers/?limit=1')).flush({ papers: [], total: 12 });
    http.expectOne(r => r.url.includes('/author-review-queue/stats/')).flush({ pending: 3 });
    http.expectOne(r => r.url.includes('/paper-submissions/?role=reviewer')).error(new ProgressEvent('error'));
    http.expectNone(r => r.url.includes('/duplicates/'));
    fixture.detectChanges();
    expect(groups()[0].textContent!.replace(/\s+/g, ' ').trim()).toBe('Review 15');
    toggle('Review');
    const link = (name: string) => [...el.querySelectorAll('nav a')].find(a => a.textContent!.includes(name))!
      .textContent!.replace(/\s+/g, ' ').trim();
    expect(link('Affiliation Review')).toBe('Affiliation Review 12');
    expect(link('Paper Submissions')).toBe('Paper Submissions');
  });

  it('does not ask for counts the person may not see', async () => {
    const { http } = await open([], '/', 'Researcher');
    http.expectNone(r => /affiliation-review|author-review-queue|paper-submissions/.test(r.url));
  });
});
