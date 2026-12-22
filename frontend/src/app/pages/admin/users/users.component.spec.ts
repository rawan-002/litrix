import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { UsersComponent } from './users.component';

const base = {
  Email: 'a@example.com', FullName_Ar: null, ScholarDisplayName: null, FirstName: 'Test', MiddleName: null,
  LastName: 'User', UserType: 'Researcher', AccountStatus: 'Active', IsActive: true, EmailVerified: true,
  Scholar_ID: null, Orcid_ID: null, Scopus_ID: null, LastLoginAt: null, CreatedAt: '2026-01-01',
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
