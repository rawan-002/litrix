import { Type } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { AuditComponent } from '../../pages/admin/audit/audit.component';
import { InvitationsComponent } from '../../pages/admin/invitations/invitations.component';
import { RegistrationsComponent } from '../../pages/admin/registrations/registrations.component';
import { UsersComponent } from '../../pages/admin/users/users.component';
import { MyReportsComponent } from '../../pages/my-reports/my-reports.component';
import { NotificationsComponent } from '../../pages/notifications/notifications.component';

const PAGES: [Type<any>, string, object, string][] = [
  [AuditComponent, '/audit-log/', { logs: [] }, 'No audit log entries'],
  [InvitationsComponent, '/invitations/', { invitations: [] }, 'No invitations issued yet.'],
  [RegistrationsComponent, '/registrations/', { requests: [] }, 'No pending requests'],
  [UsersComponent, '/auth/users/', { users: [] }, 'No users found'],
  [MyReportsComponent, '/my-reports/', { submissions: [] }, 'No reports yet'],
  [NotificationsComponent, '/notifications/', { notifications: [], unread_count: 0 }, 'No notifications'],
];

describe('A list that could not be loaded', () => {
  for (const [page, url, none, empty] of PAGES) {
    it(`${page.name} says so instead of "${empty}", and can try again`, () => {
      TestBed.configureTestingModule({ providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])] });
      const http = TestBed.inject(HttpTestingController), fixture = TestBed.createComponent(page);
      const root = fixture.nativeElement as HTMLElement, list = () => http.expectOne(r => r.url.endsWith(url));
      fixture.detectChanges();
      expect(root.querySelector('app-loading')).toBeTruthy();

      list().flush('', { status: 500, statusText: 'Server Error' });
      fixture.detectChanges();
      expect(root.querySelector('app-load-error [role=alert]')!.textContent).toContain('Could not load');
      expect(root.textContent).not.toContain(empty);

      root.querySelector<HTMLButtonElement>('app-load-error button')!.click();
      list().flush(none);
      fixture.detectChanges();
      expect(root.querySelector('app-load-error')).toBeNull();
      expect(root.textContent).toContain(empty);
    });
  }
});
