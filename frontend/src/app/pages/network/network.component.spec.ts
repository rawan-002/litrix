import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { AuthService } from '../../core/services/auth.service';
import { NetworkComponent } from './network.component';

const graph = (litrix_id: string, papers: number) => ({
  center: { user_id: 1, name_ar: '', name_en: `Person ${litrix_id}`, litrix_id, dept: 'CS', papers },
  nodes: [], edges: [], insights: { total_collaborators: 0, internal: 0, external: 0 }, filters: {},
});

describe('NetworkComponent for an account without papers', () => {
  let http: HttpTestingController;

  function open(litrix_id: string | null) {
    TestBed.configureTestingModule({
      imports: [NetworkComponent],
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
        { provide: AuthService, useValue: { user: () => ({ litrix_id }) } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(NetworkComponent);
    fixture.detectChanges();
    return { fixture, el: fixture.nativeElement as HTMLElement };
  }
  const network = (id: string) => http.expectOne(r => r.url.endsWith(`/researchers/${id}/network/`));

  it('asks to choose a researcher instead of opening an empty graph', () => {
    const { fixture, el } = open('Lit-1');
    network('Lit-1').flush(graph('Lit-1', 0));
    fixture.detectChanges();
    expect(el.textContent).toContain('Choose a researcher');
    expect(el.querySelector('input[type=search]')).not.toBeNull();
    expect(el.querySelector('.network__body')).toBeNull();
  });

  it('does not open the graph of somebody else for an account without a Litrix ID', () => {
    const { el } = open(null);
    http.expectNone(r => r.url.includes('/network/'));
    expect(el.textContent).toContain('Choose a researcher');
  });

  it('searches, opens the graph of the chosen researcher, and lets the account change it', async () => {
    const { fixture, el } = open(null);
    fixture.componentInstance.onSearch('person');
    await new Promise(r => setTimeout(r, 300));
    http.expectOne(r => r.url.endsWith('/search/') && r.params.get('q') === 'person').flush({
      profiles: [{ user_id: 2, litrix_id: 'Lit-2', full_name_en: 'Person Two', full_name_ar: null, department_name: 'CS', papers: 7 }],
      papers: [], papers_has_more: false, has_full_access: true,
    });
    fixture.detectChanges();
    const result = el.querySelector<HTMLButtonElement>('.chooser li button')!;
    expect(result.textContent!.replace(/\s+/g, ' ')).toContain('Person Two CS · 7 papers');
    result.click();
    network('Lit-2').flush(graph('Lit-2', 7));
    fixture.detectChanges();
    expect(el.textContent).toContain('Person Lit-2');
    expect(el.textContent).toContain('Selected researcher');
    [...el.querySelectorAll('button')].find(b => b.textContent === 'Change researcher')!.click();
    fixture.detectChanges();
    expect(el.textContent).toContain('Choose a researcher');
  });

  it('opens the own graph of an account with papers', () => {
    const { fixture, el } = open('Lit-1');
    network('Lit-1').flush(graph('Lit-1', 3));
    fixture.detectChanges();
    expect(el.textContent).not.toContain('Choose a researcher');
    expect(el.textContent).not.toContain('Change researcher');
  });
});
