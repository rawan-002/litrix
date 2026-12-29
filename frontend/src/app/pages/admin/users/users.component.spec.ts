import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { DialogService } from '../../../shared/feedback/dialog.service';
import { ToastService } from '../../../shared/feedback/toast.service';
import { UsersComponent } from './users.component';

const base = {
  Email: 'a@example.com', FullName_Ar: null, ScholarDisplayName: null, FirstName: 'Test', MiddleName: null,
  LastName: 'User', UserType: 'Researcher', AccountStatus: 'Active', IsActive: true, EmailVerified: true,
  Scholar_ID: null, Orcid_ID: null, Scopus_ID: null, WosResearcherID: null, LastLoginAt: null, CreatedAt: '2026-01-01',
  RoleID: null, role_name: null, AcademicRank: 'Lecturer',
};

describe('UsersComponent - department and transfer', () => {
  function render(dept: { DepartmentID: number | null; DepartmentName: string | null; IsCurrentPosition: boolean | null }) {
    TestBed.configureTestingModule({
      imports: [UsersComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    const http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(UsersComponent);
    http.expectOne(r => r.url.endsWith('/users/')).flush({ users: [{ ...base, UserID: 1, ...dept }] });
    http.expectOne(r => r.url.endsWith('/roles/')).flush({ roles: [] });
    http.expectOne(r => r.url.endsWith('/departments/')).flush({
      departments: [{ department_id: 10, department_name: 'CS' }, { department_id: 11, department_name: 'IT' }],
    });
    fixture.detectChanges();
    // The table row and the card must both show it.
    const card = fixture.nativeElement.querySelector('ul > li').textContent as string;
    if (dept.DepartmentName) expect(card).toContain(dept.DepartmentName);
    const rowText = fixture.nativeElement.querySelector('tbody tr').textContent as string;
    const user = fixture.componentInstance.users()[0];
    fixture.componentInstance.askTransfer(user);
    fixture.detectChanges();
    return { fixture, cmp: fixture.componentInstance, http, rowText, text: () => fixture.nativeElement.textContent as string };
  }

  it('shows the department and preselects the current one in the transfer modal', () => {
    const { cmp, http, rowText, text } = render({ DepartmentID: 11, DepartmentName: 'IT', IsCurrentPosition: true });
    expect(rowText).toContain('IT');
    expect(text()).toContain('Current department: IT');
    expect(cmp.transferForm()?.department_id).toBe(11);

    cmp.confirmTransfer();                       // same department: nothing is sent
    http.expectNone(r => r.url.endsWith('/transfer/'));

    cmp.transferForm.update(f => ({ ...f!, department_id: 10 }));
    cmp.confirmTransfer();
    const req = http.expectOne(r => r.url.endsWith('/users/1/transfer/'));
    expect(req.request.body.department_id).toBe(10);
  });

  it('does not present a past department as the current one', () => {
    const { cmp, text } = render({ DepartmentID: 11, DepartmentName: 'IT', IsCurrentPosition: false });
    expect(text()).toContain('Current department: None');
    expect(cmp.transferForm()?.department_id).toBeNull();
  });
});

describe('UsersComponent - actions menu', () => {
  const user = (id: number, extra = {}) => ({
    ...base, UserID: id, FirstName: `User${id}`, DepartmentID: null, DepartmentName: null, IsCurrentPosition: null, ...extra,
  });

  function setup() {
    TestBed.configureTestingModule({
      imports: [UsersComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    const http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(UsersComponent);
    http.expectOne(r => r.url.endsWith('/users/')).flush({ users: [user(1), user(2, { IsActive: false })] });
    http.expectOne(r => r.url.endsWith('/roles/')).flush({ roles: [] });
    http.expectOne(r => r.url.endsWith('/departments/')).flush({ departments: [] });
    fixture.detectChanges();
    fixture.componentInstance.statusFilter.set('all');
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;
    document.body.appendChild(root);
    const triggers = () => Array.from(root.querySelectorAll<HTMLButtonElement>('tbody [aria-haspopup="menu"]'));
    const menus = () => Array.from(root.querySelectorAll<HTMLElement>('[role="menu"]'));
    const labels = () => Array.from(menus()[0].querySelectorAll('[role="menuitem"]')).map(e => e.textContent!.trim());
    const open = (i: number) => { triggers()[i].click(); fixture.detectChanges(); };
    return { fixture, cmp: fixture.componentInstance, root, triggers, menus, labels, open };
  }

  it('lists the actions in order, with Activate for an inactive user', () => {
    const { labels, open, triggers } = setup();
    expect(triggers()[0].getAttribute('aria-label')).toBe('More actions for User1 User');
    expect(triggers()[0].getAttribute('aria-expanded')).toBe('false');
    open(0);
    expect(triggers()[0].getAttribute('aria-expanded')).toBe('true');
    expect(labels()).toEqual(['Transfer department', 'Change rank', 'Change role', 'Deactivate', 'Delete']);
    open(1);
    expect(labels()).toEqual(['Transfer department', 'Change rank', 'Change role', 'Activate', 'Delete']);
  });

  it('keeps one menu open and closes on outside press, Escape, scroll and toggle', () => {
    const { fixture, menus, open, triggers } = setup();
    const closers: (() => void)[] = [
      () => document.body.dispatchEvent(new Event('pointerdown', { bubbles: true })),
      () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })),
      () => {
        document.body.dispatchEvent(new Event('scroll'));   // late event, nothing moved
        fixture.detectChanges();
        expect(menus().length).toBe(1);
        const moved = vi.spyOn(triggers()[1], 'getBoundingClientRect').mockReturnValue({ top: 50 } as DOMRect);
        document.body.dispatchEvent(new Event('scroll'));
        moved.mockRestore();
      },
      () => triggers()[1].click(),
    ];
    for (const close of closers) {
      open(0);
      open(1);
      expect(menus().length).toBe(1);
      close();
      fixture.detectChanges();
      expect(menus().length).toBe(0);
    }
  });

  it('closes after choosing an item and runs that action', () => {
    const { fixture, cmp, menus, open } = setup();
    open(1);
    (menus()[0].querySelectorAll('[role="menuitem"]')[1] as HTMLElement).click();
    fixture.detectChanges();
    expect(menus().length).toBe(0);
    expect(cmp.rankEditingUser()?.UserID).toBe(2);
  });

  it('disables Edit and the menu while the row is saving or deleting', () => {
    const { fixture, cmp, root, triggers } = setup();
    for (const busy of [cmp.busyId, cmp.deletingId]) {
      busy.set(1);
      fixture.detectChanges();
      expect(triggers().map(t => t.disabled)).toEqual([true, false]);
      expect(root.querySelector<HTMLButtonElement>('tbody [title^="Edit"]')!.disabled).toBe(true);
      busy.set(null);
    }
  });
});

describe('UsersComponent - Web of Science ResearcherID', () => {
  function setup(id: string | null) {
    TestBed.configureTestingModule({
      imports: [UsersComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    const http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(UsersComponent);
    http.expectOne(r => r.url.endsWith('/users/')).flush({
      users: [{ ...base, UserID: 1, DepartmentID: null, DepartmentName: null, IsCurrentPosition: null, WosResearcherID: id }],
    });
    http.expectOne(r => r.url.endsWith('/roles/')).flush({ roles: [] });
    http.expectOne(r => r.url.endsWith('/departments/')).flush({ departments: [] });
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;
    const cmp = fixture.componentInstance;
    cmp.askEdit(cmp.users()[0]);
    fixture.detectChanges();
    const type = (value: string) => {
      const input = root.querySelector<HTMLInputElement>('#edit-wos-researcher-id')!;
      input.value = value;
      input.dispatchEvent(new Event('input'));
    };
    return { cmp, http, root, type };
  }

  it('shows the ID in the table row and the card, and only when there is one', () => {
    const { root } = setup('F-6616-2012');
    for (const place of ['tbody tr', 'ul > li']) {
      expect(root.querySelector(place)!.textContent).toContain('W: F-6616-2012');
    }
    TestBed.resetTestingModule();
    expect(setup(null).root.querySelector('tbody tr')!.textContent).not.toContain('W:');
  });

  it('sends only the changed ID, trimmed, and an empty value to remove it', () => {
    for (const [stored, typed, sent] of [[null, ' F-6616-2012 ', 'F-6616-2012'], ['F-6616-2012', '', '']] as const) {
      const { cmp, http, type } = setup(stored);
      type(typed);
      cmp.saveEdit();
      const req = http.expectOne(r => r.method === 'PATCH' && r.url.endsWith('/users/1/'));
      expect(req.request.body).toEqual({ wos_researcher_id: sent });
      TestBed.resetTestingModule();
    }
  });

  it('sends nothing when the ID did not change', () => {
    const { cmp, http, type } = setup('F-6616-2012');
    type('F-6616-2012 ');
    cmp.saveEdit();
    http.expectNone(r => r.method === 'PATCH');
    expect(cmp.editingUser()).toBeNull();
  });

  it('shows the server message and keeps the form open when the ID is taken', () => {
    const { cmp, http, type } = setup(null);
    type('F-6616-2012');
    cmp.saveEdit();
    const error = 'ResearcherID F-6616-2012 already belongs to another user.';
    http.expectOne(r => r.method === 'PATCH').flush({ error }, { status: 409, statusText: 'Conflict' });
    expect(TestBed.inject(ToastService).toasts()).toMatchObject([{ kind: 'error', text: error }]);
    expect(cmp.editForm()?.wos_researcher_id).toBe('F-6616-2012');
  });
});

describe('UsersComponent - names, roles and filters', () => {
  const person = (UserID: number, extra: object) => ({
    ...base, UserID, DepartmentID: null, DepartmentName: null, IsCurrentPosition: null, RoleID: 1, role_name: 'Researcher', ...extra,
  });
  const USERS = [
    person(1, { FirstName: 'Zahra', LastName: 'Example', DepartmentID: 10, DepartmentName: 'CS', IsCurrentPosition: true }),
    person(2, { FirstName: null, LastName: null, FullName_Ar: 'اسم للاختبار', Email: 'pending.2@litrix.placeholder', EmailVerified: false }),
    person(3, { FirstName: null, LastName: null, Email: 'scholar.x3@litrix.placeholder', EmailVerified: false, RoleID: null, role_name: null }),
    person(4, { FirstName: 'Adam', LastName: 'Sample', EmailVerified: false, IsActive: false, RoleID: 2, role_name: 'HoD' }),
  ];

  function setup(status: 'all' | null = 'all') {
    TestBed.configureTestingModule({
      imports: [UsersComponent], providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    const http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(UsersComponent);
    http.expectOne(r => r.url.endsWith('/users/')).flush({ users: USERS });
    http.expectOne(r => r.url.endsWith('/roles/')).flush({ roles: [{ RoleID: 1, Name: 'Researcher' }, { RoleID: 2, Name: 'HoD' }] });
    http.expectOne(r => r.url.endsWith('/departments/')).flush({ departments: [{ department_id: 10, department_name: 'CS' }] });
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;
    const cmp = fixture.componentInstance;
    if (status) cmp.statusFilter.set(status);
    fixture.detectChanges();
    const ids = () => cmp.filtered().map(u => u.UserID);
    const row = (id: number) => root.querySelectorAll('tbody tr')[ids().indexOf(id)].textContent!.replace(/\s+/g, ' ');
    return { fixture, http, root, cmp, ids, row, user: (id: number) => cmp.users().find(u => u.UserID === id)! };
  }
  const click = (root: HTMLElement, text: string) =>
    [...root.querySelectorAll('button')].find(b => b.textContent!.trim() === text)!.click();

  it('never shows a placeholder address, and falls back to the Arabic name, then to the id', () => {
    const { root, cmp, row, user } = setup();
    expect(root.textContent).not.toContain('litrix.placeholder');
    expect(row(2)).toContain('اسم للاختبار No email yet');
    expect(row(3)).toContain('User #3 No email yet');
    cmp.askEdit(user(2));
    expect(cmp.editForm()!.email).toBe('');
    cmp.search.set('pending');
    expect(cmp.filtered()).toEqual([]);
  });

  it('leaves the placeholder address alone when something else is saved', () => {
    const { cmp, http, user } = setup();
    cmp.askEdit(user(2));
    cmp.patchForm('first_name', 'New');
    cmp.saveEdit();
    expect(http.expectOne(r => r.method === 'PATCH').request.body).toEqual({ first_name: 'New' });
  });

  it('says unverified only for a real address', () => {
    const { row } = setup();
    expect([1, 2, 3, 4].map(id => row(id).includes('unverified'))).toEqual([false, false, false, true]);
  });

  it('shows the role as text and changes it from the menu after naming the person and both roles', () => {
    const { fixture, http, root, cmp, row, user } = setup();
    expect(root.querySelector('tbody select, ul > li select')).toBeNull();
    expect(row(4)).toContain('HoD');
    expect(row(3)).toContain('No role');
    cmp.chooseMenuItem(user(1), 'role');
    cmp.confirmRoleChange();                      // the same role: nothing is sent
    cmp.newRoleId.set(2);
    fixture.detectChanges();
    const dialog = root.querySelector('[role=dialog]')!;
    expect(dialog.textContent!.replace(/\s+/g, ' ')).toContain('Change the role of Zahra Example from Researcher to HoD?');
    [...dialog.querySelectorAll('button')].at(-1)!.click();
    expect(http.expectOne(r => r.method === 'PATCH' && r.url.endsWith('/users/1/')).request.body).toEqual({ role_id: 2 });
  });

  it('asks once more before Edit saves a new role', () => {
    const { fixture, http, root, cmp, user } = setup();
    cmp.askEdit(user(1));
    cmp.patchForm('role_id', 2);
    cmp.saveEdit();
    http.expectNone(r => r.method === 'PATCH');
    fixture.detectChanges();
    expect(root.querySelector('[role=alert]')!.textContent!.replace(/\s+/g, ' '))
      .toContain('Change the role of Zahra Example from Researcher to HoD?');
    click(root, 'Yes, change role and save');
    expect(http.expectOne(r => r.method === 'PATCH').request.body).toEqual({ role_id: 2 });
  });

  it('filters by department, role and status, and sorts by name', () => {
    const { cmp, ids } = setup();
    const named = ids().filter(id => id !== 2);
    expect(named).toEqual([4, 3, 1]);             // Adam, User #3, Zahra
    cmp.sort.set('name-desc');
    expect(ids().filter(id => id !== 2)).toEqual([1, 3, 4]);
    cmp.sort.set('newest');
    expect(ids()).toEqual([1, 2, 3, 4]);          // the order of the server
    cmp.departmentFilter.set(10);
    expect(ids()).toEqual([1]);
    cmp.departmentFilter.set(null);
    expect(ids()).toEqual([2, 3, 4]);
    cmp.roleFilter.set(null);
    expect(ids()).toEqual([3]);
    cmp.clearFilters();
    expect([cmp.statusFilter(), cmp.hasFilter()]).toEqual(['active', false]);
    const byStatus = (s: 'active' | 'inactive' | 'unverified' | 'no-email') => { cmp.statusFilter.set(s); return ids(); };
    expect([byStatus('active'), byStatus('inactive'), byStatus('unverified'), byStatus('no-email')])
      .toEqual([[1, 2, 3], [4], [4], [2, 3]]);
  });

  it('opens with the active users and says how many inactive ones are hidden', async () => {
    const { fixture, root, cmp, ids } = setup(null);
    const counter = () => root.querySelector('app-page-header .tabular-nums')!.textContent!.replace(/\s+/g, ' ').trim();
    expect(ids().includes(4)).toBe(false);
    await fixture.whenStable();
    expect(root.querySelector<HTMLSelectElement>('select[aria-label=Status]')!.value).toBe('active');
    expect(counter()).toBe('3 / 4 · 1 inactive hidden');
    cmp.search.set('adam');                       // only the inactive one matches
    fixture.detectChanges();
    expect(counter()).toBe('0 / 4 · 1 inactive hidden');
    cmp.search.set('zahra');
    fixture.detectChanges();
    expect(counter()).toBe('1 / 4');
    cmp.clearFilters();
    for (const [status, text] of [['all', '4 / 4'], ['inactive', '1 / 4']] as const) {
      cmp.statusFilter.set(status);
      fixture.detectChanges();
      expect(counter()).toBe(text);
    }
  });

  it('says what deactivating does', async () => {
    const { cmp, user } = setup();
    const confirm = vi.spyOn(TestBed.inject(DialogService), 'confirm').mockResolvedValue(false);
    await cmp.toggleActive(user(1));
    const { text } = confirm.mock.calls[0][0] as { text: string };
    for (const part of ['not be able to log in', 'not be shown on the site', 'not be counted as a researcher', 'papers stay']) {
      expect(text).toContain(part);
    }
  });
});
