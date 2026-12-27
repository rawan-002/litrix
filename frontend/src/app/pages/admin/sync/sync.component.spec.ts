import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { SyncComponent } from './sync.component';

describe('SyncComponent - failed jobs', () => {
  const job = (JobID: number, Status: string, ErrorMessage: string | null) => ({
    JobID, Status, ErrorMessage, Source: 'scholar', StartedAt: null, FinishedAt: null, CreatedAt: '2026-12-27',
    UserID: 1, FullName_Ar: null, FullName_En: 'Test User', FirstName: null, LastName: null, Email: null,
    triggered_by_name: null,
  });

  it('shows why a job failed, and nothing under the others', () => {
    TestBed.configureTestingModule({
      imports: [SyncComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    const http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(SyncComponent);
    http.expectOne(r => r.url.endsWith('/sync/researchers/')).flush({ researchers: [], cooldown_days: 7 });
    http.expectOne(r => r.url.endsWith('/sync/jobs/')).flush({
      jobs: [job(1, 'failed', 'Google Scholar could not be read.'), job(2, 'failed', null), job(3, 'completed', null)],
    });
    fixture.detectChanges();
    const messages = [...fixture.nativeElement.querySelectorAll('p.text-red-700')]
      .map((p: any) => p.textContent.trim());
    expect(messages).toEqual(['Google Scholar could not be read.', 'The job failed without a message.']);
    fixture.destroy();
  });
});
