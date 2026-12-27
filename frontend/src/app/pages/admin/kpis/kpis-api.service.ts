// HTTP calls of the Accreditation KPIs page (backend/analytics/kpi_views.py). Read-only.
import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable } from 'rxjs';
import { environment } from '../../../../environments/environment';

export type KpiListKind = 'p09' | 'p10' | 'p11' | 'all';

export interface KpiRow {
  department_id: number | null;   // null = the college total
  name: string;
  eligible_faculty: number;
  published: number;
  p09: number;
  papers: number;
  p10: number;
  citations: number;
  p11: number;
  published_outside_faculty: number;
  all_official_papers: number;
}

export interface KpiHistoryValue {
  year: number;
  p09: number;
  p10: number;
  published_outside_faculty: number;
}

export interface KpiPerson {
  user_id: number;
  litrix_id: string | null;
  name: string;
  rank: string | null;
  departments: string[];
}

export interface KpiSummary {
  year: number;
  years: number[];
  rows: KpiRow[];
  history_years: number[];
  history: { department_id: number | null; name: string; values: KpiHistoryValue[] }[];
  unknown_rank: KpiPerson[];
  pg12: string;
  how_calculated: string[];
}

export interface KpiFacultyMember extends KpiPerson {
  papers: number;
  in_faculty_list: boolean;
}

export interface KpiPaper {
  paper_id: number;
  title: string | null;
  doi: string | null;
  year: number | null;
  journal: string | null;
  link: string | null;
  citations: number;
  authors: { name: string; litrix_id: string | null; counted: boolean }[];
}

export interface KpiList {
  published?: KpiFacultyMember[];
  not_published?: KpiFacultyMember[];
  papers?: KpiPaper[];
}

@Injectable({ providedIn: 'root' })
export class KpisApiService {
  private readonly http = inject(HttpClient);
  private readonly base = `${environment.apiBaseUrl}/accreditation-kpis`;

  /** Without a year the server uses the current one. */
  summary(year: number | null): Observable<KpiSummary> {
    return this.http.get<KpiSummary>(`${this.base}/${year ? `?year=${year}` : ''}`);
  }

  list(kpi: KpiListKind, year: number, departmentId: number | null): Observable<KpiList> {
    const department = departmentId === null ? '' : `&department_id=${departmentId}`;
    return this.http.get<KpiList>(`${this.base}/list/?kpi=${kpi}&year=${year}${department}`);
  }

  exportExcel(year: number): Observable<Blob> {
    return this.http.get(`${this.base}/export/?year=${year}`, { responseType: 'blob' });
  }
}
