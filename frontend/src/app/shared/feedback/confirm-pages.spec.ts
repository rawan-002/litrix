import { Type } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ActivatedRoute, convertToParamMap, provideRouter } from '@angular/router';
import { of } from 'rxjs';
import { CampaignsComponent } from '../../pages/admin/campaigns/campaigns.component';
import { InvitationsComponent } from '../../pages/admin/invitations/invitations.component';
import { RolesComponent } from '../../pages/admin/roles/roles.component';
import { SyncComponent } from '../../pages/admin/sync/sync.component';
import { UsersComponent } from '../../pages/admin/users/users.component';
import { MyReportDetailComponent } from '../../pages/my-reports/my-report-detail.component';
import { DialogService } from './dialog.service';

/** Every action that asks first: Cancel sends nothing, the button of the dialog sends the request. */
interface Case { name: string; page: Type<any>; act: (page: any) => void; says: string; sends: string; destructive?: boolean; }

const user = (IsActive: boolean) => ({ UserID: 5, FirstName: 'Nora', LastName: 'Example', FullName_Ar: null, ScholarDisplayName: null, IsActive });
const report = { campaign_id: 7, title: 'Report 2026' };
const invitation = { InvitationID: 3, InvitedEmail: 'nora@example.com' };
const ready = (page: any, undecided: boolean) => {
  page.submission.set({ is_editable: true });
  page.campaign.set(report);
  page.papers.set([{ paper_id: 1, decision: undecided ? null : { decision: 'confirmed' } }]);
};

const CASES: Case[] = [
  { name: 'close a report', page: CampaignsComponent, act: p => p.close(report), says: 'Close "Report 2026"?', sends: 'POST /campaigns/7/close/', destructive: true },
  { name: 'delete a report', page: CampaignsComponent, act: p => p.archive(report), says: 'Delete "Report 2026"?', sends: 'DELETE /campaigns/7/', destructive: true },
  { name: 'revoke an invitation', page: InvitationsComponent, act: p => p.revoke({ ...invitation, status: 'pending' }), says: 'Revoke invitation for nora@example.com?', sends: 'DELETE /invitations/3/', destructive: true },
  { name: 'delete an invitation', page: InvitationsComponent, act: p => p.revoke({ ...invitation, status: 'expired' }), says: 'Delete invitation for nora@example.com?', sends: 'DELETE /invitations/3/', destructive: true },
  { name: 'delete a role', page: RolesComponent, act: p => { p.roles.set([{ RoleID: 9, Name: 'Editor' }]); p.deleteRole(9); }, says: 'Delete the role "Editor"?', sends: 'DELETE /roles/9/', destructive: true },
  { name: 'force a re-sync', page: SyncComponent, act: p => { p.researchers.set([{ UserID: 5, FullName_En: 'Nora Example' }]); p.forceSync(5, 'scholar', 12); }, says: 'Force a re-sync of Nora Example?', sends: 'POST /sync/trigger/' },
  { name: 'refresh citations with paid lookups', page: SyncComponent, act: p => { p.citBudget.set(20); p.triggerCitations(); }, says: '20 PAID SerpAPI credits', sends: 'POST /sync/refresh-citations/' },
  { name: 'scrape new papers', page: SyncComponent, act: p => p.triggerNewPapers(), says: 'Scrape NEW papers only', sends: 'POST /sync/scrape-new/' },
  { name: 'deactivate a user', page: UsersComponent, act: p => p.toggleActive(user(true)), says: 'Deactivate Nora Example?', sends: 'PATCH /users/5/', destructive: true },
  { name: 'activate a user', page: UsersComponent, act: p => p.toggleActive(user(false)), says: 'Activate Nora Example?', sends: 'PATCH /users/5/' },
  { name: 'remove a missing paper', page: MyReportDetailComponent, act: p => { ready(p, true); p.removeMissing({ decision_id: 4, title: 'A lost paper' }); }, says: 'Remove "A lost paper"', sends: 'DELETE /my-reports/2/decisions/4/', destructive: true },
  { name: 'submit a report with undecided papers', page: MyReportDetailComponent, act: p => { ready(p, true); p.submit(); }, says: 'You have 1 paper without a decision.', sends: 'POST /my-reports/2/submit/' },
  { name: 'submit a report', page: MyReportDetailComponent, act: p => { ready(p, false); p.submit(); }, says: 'Submit "Report 2026"?', sends: 'POST /my-reports/2/submit/' },
];

describe('Actions that ask first', () => {
  const settle = () => new Promise(resolve => setTimeout(resolve));

  function open(page: Type<any>) {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
        { provide: ActivatedRoute, useValue: { paramMap: of(convertToParamMap({ id: '2' })) } },
      ],
    });
    const http = TestBed.inject(HttpTestingController), dialog = TestBed.inject(DialogService);
    const fixture = TestBed.createComponent(page);   // not rendered: only what it sends matters here
    http.match(() => true);                          // the answers the page loads at first
    const changes = () => http.match(r => r.method !== 'GET').map(r => `${r.request.method} ${new URL(r.request.url).pathname}`);
    return { cmp: fixture.componentInstance, dialog, changes };
  }

  for (const c of CASES) {
    it(`${c.name}: Cancel does nothing`, async () => {
      const { cmp, dialog, changes } = open(c.page);
      c.act(cmp);
      const question = dialog.question()!;
      expect(`${question.title} ${question.text ?? ''}`).toContain(c.says);
      expect(!!question.destructive).toBe(!!c.destructive);
      expect(changes()).toEqual([]);                 // nothing before the answer

      dialog.answer(false);
      await settle();
      expect(changes()).toEqual([]);

      c.act(cmp);
      dialog.answer(true);
      await settle();
      const sent = changes();
      expect(sent.length).toBe(1);
      expect(sent[0].replace(/ .*?(?=\/(campaigns|invitations|roles|sync|users|my-reports)\/)/, ' ')).toBe(c.sends);
    });
  }

  it('a cooldown answer asks before the forced re-sync, and Cancel sends nothing more', async () => {
    const { cmp, dialog } = open(SyncComponent);
    const http = TestBed.inject(HttpTestingController);
    const sync = () => http.expectOne(r => r.url.endsWith('/sync/trigger/'));
    const refuse = () => sync().flush({ error: 'in_cooldown', message: 'Synced 2 days ago.' }, { status: 409, statusText: 'Conflict' });
    cmp.researchers.set([{ UserID: 5, FullName_En: 'Nora Example' }]);

    cmp.trigger(5, 'orcid');
    refuse();
    expect(dialog.question()).toMatchObject({ title: 'Force a re-sync of Nora Example?', text: 'Synced 2 days ago.' });
    dialog.answer(false);
    await settle();
    http.expectNone(r => r.url.endsWith('/sync/trigger/'));

    cmp.trigger(5, 'orcid');
    refuse();
    dialog.answer(true);
    await settle();
    expect(sync().request.body).toEqual({ user_id: 5, source: 'orcid', force: true });
  });
});
