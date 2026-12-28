// HTTP calls of the Web of Science import page (backend/analytics/wos_import_views.py).
// The server keeps no file: preview, export and import each send the files again.
import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable } from 'rxjs';
import { environment } from '../../../../environments/environment';

export type WosGroup = 'stored' | 'ready' | 'review' | 'skipped';

export interface WosMember {
  userId: number;
  name: string;
  litrixId: string | null;
  matchedBy: string;
  printedName: string | null;
  addresses: string[];
  reason: string | null;
}

export interface WosItem {
  id: string;
  hash: string;            // what the import would do; it stops when this changed
  group: WosGroup;
  selectable: boolean;
  url: string;
  title: string;
  authors: string[];
  authorCount: number;
  journal: string;
  year: number;
  published: string;
  documentType: string;
  doi: string | null;
  indexes: string[];
  paper: { paperId: number; title: string; year: number | null } | null;
  members: WosMember[];
  albahaAuthors: { name: string; addresses: string[] }[];
  adds: { label: string; value: string }[];
  reasons: { code: string; text: string }[];
  notes: string[];
}

export interface WosPreview {
  files: { file: string; records: number }[];
  problems: string[];
  counts: Record<WosGroup, number>;
  items: WosItem[];
}

export interface WosCounts { added: number; review: number; updated: number; }

export interface WosResult {
  importRunId: number;
  counts: WosCounts;
  papers: { paperId: number; title: string; group: WosGroup; doi: string | null }[];
}

export interface WosPastImport {
  importRunId: number;
  date: string;
  user: string;
  files: string[];
  counts: WosCounts | null;     // null for a run of the command line tool
  total: number;
}

export interface WosOverview {
  imports: WosPastImport[];
  limits: { files: number; megabytes: number; records: number };
}

@Injectable({ providedIn: 'root' })
export class WosImportApiService {
  private readonly http = inject(HttpClient);
  private readonly base = `${environment.apiBaseUrl}/wos-import`;

  overview(): Observable<WosOverview> {
    return this.http.get<WosOverview>(`${this.base}/`);
  }

  preview(files: File[]): Observable<WosPreview> {
    return this.http.post<WosPreview>(`${this.base}/preview/`, this.form(files));
  }

  exportExcel(files: File[]): Observable<Blob> {
    return this.http.post(`${this.base}/export/`, this.form(files), { responseType: 'blob' });
  }

  import(files: File[], items: WosItem[]): Observable<WosResult> {
    const form = this.form(files);
    form.append('selection', JSON.stringify(Object.fromEntries(items.map(i => [i.id, i.hash]))));
    return this.http.post<WosResult>(`${this.base}/import/`, form);
  }

  private form(files: File[]): FormData {
    const form = new FormData();
    files.forEach(f => form.append('files', f, f.name));
    return form;
  }
}
