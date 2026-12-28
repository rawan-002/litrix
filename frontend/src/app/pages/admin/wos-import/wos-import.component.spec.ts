import { ComponentFixture, TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { WosImportComponent } from './wos-import.component';
import { environment } from '../../../../environments/environment';

const BASE = `${environment.apiBaseUrl}/wos-import`;
const LIMITS = { files: 5, megabytes: 15, records: 1000 };

const item = (id: string, group: string, extra = {}) => ({
  id, hash: `hash-${id}`, group, selectable: group !== 'skipped', url: `https://example.test/${id}`, title: `Paper ${id}`,
  authors: ['Harbiqui, Sami'], authorCount: 1, journal: 'Invented Journal', year: 2025, published: '2025-03',
  documentType: 'Article', doi: `10.9999/${id}`, indexes: ['SCIE'], paper: null, members: [], albahaAuthors: [], adds: [],
  reasons: [], notes: [], ...extra,
});
const items = [
  item('s1', 'stored', { paper: { paperId: 41, title: 'Paper s1', year: 2025 }, adds: [{ label: 'WoS record', value: 's1' }] }),
  item('s2', 'stored', { paper: { paperId: 42, title: 'Paper s2', year: 2025 }, selectable: false }),
  item('r1', 'ready', { members: [{ userId: 1, name: 'Sami Harbiqui', litrixId: 'Lit-000001', matchedBy: 'ResearcherID', printedName: 'Harbiqui, Sami', addresses: ['Al Baha Univ'], reason: null }] }),
  item('r2', 'ready'),
  item('c1', 'review', { reasons: [{ code: 'similar_title', text: 'A similar title is stored.' }], paper: { paperId: 43, title: 'Old', year: 2020 } }),
  item('d1', 'skipped', { reasons: [{ code: 'no_member', text: 'No college member was found.' }] }),
];
const preview = {
  files: [{ file: 'a.xls', records: 6 }], problems: [], items,
  counts: { stored: 2, ready: 2, review: 1, skipped: 1 },
};

describe('WosImportComponent', () => {
  let fixture: ComponentFixture<WosImportComponent>;
  let http: HttpTestingController;
  const el = () => fixture.nativeElement as HTMLElement;
  const text = () => el().textContent!.replace(/\s+/g, ' ');
  const button = (label: string) =>
    Array.from(el().querySelectorAll('button')).find(b => b.textContent!.replace(/\s+/g, ' ').includes(label))!;
  const click = (label: string) => { button(label).click(); fixture.detectChanges(); };
  const file = new File(['x'], 'a.xls');

  function upload(answer: object = preview) {
    fixture.componentInstance.choose([file] as unknown as FileList);
    fixture.detectChanges();
    http.expectOne(`${BASE}/preview/`).flush(answer);
    fixture.detectChanges();
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [WosImportComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    fixture = TestBed.createComponent(WosImportComponent);
    http = TestBed.inject(HttpTestingController);
    fixture.detectChanges();
    http.expectOne(`${BASE}/`).flush({ imports: [], limits: LIMITS });
    fixture.detectChanges();
  });

  afterEach(() => http.verify());

  it('shows the instructions, the limits and an empty history', () => {
    expect(text()).toContain('Full Record');
    expect(text()).toContain('Up to 5 files, 15 MB each, 1,000 records together');
    expect(text()).toContain('No imports yet.');
  });

  it('lists earlier imports, with and without counts', () => {
    fixture.componentInstance.loadOverview();
    http.expectOne(`${BASE}/`).flush({ limits: LIMITS, imports: [
      { importRunId: 2, date: '2026-12-28T10:00:00Z', user: 'Ada Adminson', files: ['a.xls'], counts: { added: 3, review: 1, updated: 2 }, total: 6 },
      { importRunId: 1, date: '2026-12-01T10:00:00Z', user: 'Command line', files: ['b.xlsx'], counts: null, total: 17 }] });
    fixture.detectChanges();
    expect(text()).toContain('3 added · 2 updated · 1 to review');
    expect(text()).toContain('Command line');
    expect(text()).toContain('17 records');
  });

  it('shows the server message for a wrong file', () => {
    fixture.componentInstance.choose([file] as unknown as FileList);
    fixture.detectChanges();
    expect(text()).toContain('Comparing with the papers in Litrix');
    http.expectOne(`${BASE}/preview/`).flush({ error: 'a.xls: this is not a Full Record export.' }, { status: 400, statusText: 'Bad Request' });
    fixture.detectChanges();
    expect(el().querySelector('[role=alert]')!.textContent).toContain('not a Full Record export');
  });

  it('selects the first two groups only, and never what cannot be selected', () => {
    upload();
    expect([...fixture.componentInstance.selected()].sort()).toEqual(['r1', 'r2', 's1']);
    expect(text()).toContain('3 selected');
    expect(text()).toContain('ResearcherID');
    click('Already in Litrix');
    expect(Array.from(el().querySelectorAll<HTMLInputElement>('li input[type=checkbox]')).map(c => c.disabled)).toEqual([false, true]);
    expect(text()).toContain('Nothing to add.');
    click('Not imported');
    expect(el().querySelectorAll('li input[type=checkbox]').length).toBe(0);
    expect(text()).toContain('No college member was found.');
  });

  it('searches inside a group and selects what was found', () => {
    upload();
    const c = fixture.componentInstance;
    c.setSearch('sami r2');
    fixture.detectChanges();
    expect(c.found().map(i => i.id)).toEqual(['r2']);
    c.toggleAll();
    expect(c.selected().has('r2')).toBe(false);
    expect(c.selected().has('r1')).toBe(true);
    c.setSearch('zzz');
    fixture.detectChanges();
    expect(text()).toContain('No record matches your search.');
  });

  it('imports the selected records after a confirmation and links to the papers', () => {
    upload();
    click('Import selected');
    expect(text()).toContain('Import 3 records?');
    expect(text()).toContain('2 new, added as official papers');
    http.expectNone(`${BASE}/import/`);
    fixture.componentInstance.runImport();
    const request = http.expectOne(`${BASE}/import/`);
    expect(JSON.parse(request.request.body.get('selection'))).toEqual({ s1: 'hash-s1', r1: 'hash-r1', r2: 'hash-r2' });
    expect(request.request.body.getAll('files').length).toBe(1);
    request.flush({ importRunId: 9, counts: { added: 2, review: 0, updated: 1 }, papers: [
      { paperId: 51, title: 'Paper r1', group: 'ready', doi: null }, { paperId: 41, title: 'Paper s1', group: 'stored', doi: null }] });
    http.expectOne(`${BASE}/`).flush({ imports: [], limits: LIMITS });
    fixture.detectChanges();
    expect(text()).toContain('Import finished');
    expect(fixture.componentInstance.preview()).toBeNull();
    button('Paper r1').click();
    expect(fixture.componentInstance.openPaper()).toBe(51);
  });

  it('asks for a new preview when the data changed', () => {
    upload();
    fixture.componentInstance.runImport();
    http.expectOne(`${BASE}/import/`).flush({ error: 'preview_changed', message: 'Litrix changed since this preview.', titles: ['Paper r1'] },
      { status: 409, statusText: 'Conflict' });
    fixture.detectChanges();
    expect(text()).toContain('Litrix changed since this preview.');
    expect(button('Import selected').disabled).toBe(true);
    click('Create a new preview');
    http.expectOne(`${BASE}/preview/`).flush(preview);
    fixture.detectChanges();
    expect(button('Import selected').disabled).toBe(false);
  });

  it('says that nothing was saved when the preview gets no answer', () => {
    for (const status of [0, 502, 503, 504]) {
      fixture.componentInstance.choose([file] as unknown as FileList);
      const request = http.expectOne(`${BASE}/preview/`);
      if (status) request.flush('<html>', { status, statusText: 'Gateway' }); else request.error(new ProgressEvent('error'));
      fixture.detectChanges();
      expect(el().querySelector('[role=alert]')!.textContent)
        .toBe('The server took too long. Nothing was saved. Try again, or export fewer records per file.');
    }
  });

  it('never says that nothing was saved when the import gets no answer', () => {
    for (const status of [0, 502, 503, 504]) {
      upload();
      fixture.componentInstance.runImport();
      const request = http.expectOne(`${BASE}/import/`);
      if (status) request.flush('<html>', { status, statusText: 'Gateway' }); else request.error(new ProgressEvent('error'));
      fixture.detectChanges();
      expect(text()).toContain('No answer from the server. Create a new preview to see what was saved.');
      expect(text()).not.toContain('othing was saved');
      expect(button('Import selected').disabled).toBe(true);
    }
    click('Create a new preview');
    http.expectOne(`${BASE}/preview/`).flush(preview);
  });

  it('keeps the preview when another import is running', () => {
    upload();
    fixture.componentInstance.runImport();
    http.expectOne(`${BASE}/import/`).flush({ error: 'busy', message: 'Another Web of Science import is running.' }, { status: 409, statusText: 'Conflict' });
    fixture.detectChanges();
    expect(text()).toContain('Another Web of Science import is running.');
    expect(button('Import selected').disabled).toBe(false);
  });
});
