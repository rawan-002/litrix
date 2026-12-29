import { Type } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { AuditComponent } from '../../pages/admin/audit/audit.component';
import { CampaignsComponent } from '../../pages/admin/campaigns/campaigns.component';
import { SyncComponent } from '../../pages/admin/sync/sync.component';
import { shownEmail } from './placeholder-email';

const MADE_UP = 'pending.12@litrix.placeholder';

describe('An address made up by the import', () => {
  function open(page: Type<any>, answers: Record<string, object>) {
    TestBed.configureTestingModule({ imports: [page], providers: [provideHttpClient(), provideHttpClientTesting()] });
    const fixture = TestBed.createComponent(page), http = TestBed.inject(HttpTestingController);
    for (const [url, body] of Object.entries(answers)) http.expectOne(r => r.url.endsWith(url)).flush(body);
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;
    return { fixture, root, cmp: fixture.componentInstance };
  }

  it('is shown as "No email yet"', () => {
    expect([MADE_UP, null, 'a@example.com'].map(shownEmail)).toEqual(['No email yet', 'No email yet', 'a@example.com']);
  });

  it('is not on the Sync page, and the search does not find it', () => {
    const member = (UserID: number, FullName_En: string | null, Email: string) => ({
      UserID, Litrix_ID: `Lit-00000${UserID}`, FullName_Ar: null, FullName_En, Email, Scholar_ID: 'x', Orcid_ID: null,
      LastSyncedAt: null, papers: 1, is_in_cooldown: false, cooldown_until: null,
    });
    const { fixture, root, cmp } = open(SyncComponent, {
      '/sync/researchers/': { researchers: [member(1, 'Nora Example', MADE_UP), member(2, null, MADE_UP), member(3, 'Sami Sample', 'sami@example.com')], cooldown_days: 7 },
      '/sync/jobs/': { jobs: [{ JobID: 1, Source: 'scholar', Status: 'done', CreatedAt: '2026-12-01', UserID: 2, Email: MADE_UP }] },
    });
    expect(root.textContent).not.toContain('litrix.placeholder');
    expect(root.innerHTML).not.toContain('litrix.placeholder');       // nor in a tooltip
    for (const shown of ['No email yet', 'Researcher Lit-000002', 'sami@example.com', 'User #2']) expect(root.textContent).toContain(shown);
    cmp.search.set('placeholder');
    expect(cmp.filtered()).toEqual([]);
    cmp.search.set('sami@');
    expect(cmp.filtered().length).toBe(1);
    fixture.destroy();
  });

  it('is not in the audit log', () => {
    const log = (LogID: number, Email: string | null) => ({ LogID, Email, Action: 'user.update', TargetType: null, TargetID: null, Metadata: {}, IpAddress: null, CreatedAt: '2026-12-01', FullName_Ar: null, FullName_En: 'Nora Example' });
    const { root } = open(AuditComponent, { '/audit-log/': { logs: [log(1, MADE_UP), log(2, null)] } });
    expect(root.innerHTML).not.toContain('litrix.placeholder');
    expect(root.textContent).toContain('No email yet');
    expect(root.textContent).toContain('system');
  });

  it('is not on the research reports page', () => {
    const { fixture, root, cmp } = open(CampaignsComponent, { '/campaigns/': { campaigns: [] } });
    cmp.showDetailFor.set({
      researcher: { full_name_en: '', email: MADE_UP, litrix_id: 'Lit-000002' },
      submission: { status: 'pending' }, campaign: { target_years: [2026] }, papers: [], missing: [],
    });
    fixture.detectChanges();
    expect(root.innerHTML).not.toContain('litrix.placeholder');
    expect(root.textContent).toContain('Researcher Lit-000002');
    expect(root.textContent).toContain('No email yet');
    expect(cmp.primaryName({ Email: MADE_UP, Litrix_ID: 'Lit-000002' })).toBe('Researcher Lit-000002');
    expect(cmp.primaryName({ Email: 'a@example.com' })).toBe('a@example.com');
  });
});
