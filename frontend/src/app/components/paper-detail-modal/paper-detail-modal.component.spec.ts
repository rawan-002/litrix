import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { AuthService } from '../../core/services/auth.service';
import { environment } from '../../../environments/environment';
import { PaperDetailModalComponent } from './paper-detail-modal.component';

const DETAIL = `${environment.apiBaseUrl}/papers/7/detail/`;
const EVIDENCE = `${environment.apiBaseUrl}/affiliation-review/papers/7/wos-evidence/`;
const WOS = { indexes: ['ESCI'], url: 'https://www.webofscience.com/wos/woscc/full-record/WOS:7' };

describe('PaperDetailModalComponent Web of Science', () => {
  let http: HttpTestingController;

  function open(permissions: string[], detail: object) {
    TestBed.configureTestingModule({
      imports: [PaperDetailModalComponent],
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
        { provide: AuthService, useValue: { hasPermission: (c: string) => permissions.includes(c) } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PaperDetailModalComponent);
    fixture.componentRef.setInput('paperId', 7);
    fixture.detectChanges();
    http.expectOne(DETAIL).flush({ paper_id: 7, title: 'T', pub_year: 2025, pub_date_display: 'Dec 2025', ...detail });
    fixture.detectChanges();
    return fixture;
  }

  afterEach(() => http.verify());

  it('shows the printed address to reviewers', () => {
    const fixture = open(['review_affiliation'], { wos: WOS });
    http.expectOne(EVIDENCE).flush({ evidence: {
      wosId: 'WOS:7', url: WOS.url, documentType: 'Article', exportDate: '2026-12-23',
      members: [{ userId: 1, member: 'Ali Alharbi', printedName: 'Alharbi, A.', addresses: ['Al Baha Univ, Al Baha'] }],
    } });
    fixture.detectChanges();
    const text = fixture.nativeElement.textContent;
    for (const part of ['Dec 2025', 'Web of Science · ESCI', 'Affiliation Evidence', 'Alharbi, A.', 'Al Baha Univ, Al Baha', 'WOS:7']) {
      expect(text).toContain(part);
    }
  });

  it('never asks for the address without the permission', () => {
    const fixture = open([], { wos: WOS });
    http.expectNone(EVIDENCE);
    expect(fixture.nativeElement.textContent).toContain('Web of Science · ESCI');
    expect(fixture.nativeElement.textContent).not.toContain('Affiliation Evidence');
  });

  it('shows nothing about Web of Science when there is no record', () => {
    const fixture = open(['review_affiliation'], { wos: null });
    http.expectNone(EVIDENCE);
    expect(fixture.nativeElement.textContent).not.toContain('Web of Science');
  });
});
