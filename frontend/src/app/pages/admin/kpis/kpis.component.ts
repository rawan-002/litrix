import { Component, HostListener, OnInit, computed, inject, signal } from '@angular/core';
import { NgTemplateOutlet } from '@angular/common';
import { RouterLink } from '@angular/router';
import { Subscription } from 'rxjs';
import {
  KpiFacultyMember, KpiHistoryValue, KpiList, KpiListKind, KpiPaper, KpiRow, KpiSummary, KpisApiService,
} from './kpis-api.service';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

const PAGE = 100;

@Component({
  selector: 'app-kpis',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, NgTemplateOutlet, RouterLink],
  templateUrl: './kpis.component.html',
})
export class KpisComponent implements OnInit {
  private readonly api = inject(KpisApiService);

  readonly data = signal<KpiSummary | null>(null);
  readonly loading = signal(true);
  readonly error = signal<string | null>(null);
  readonly year = signal<number | null>(null);
  // Kept outside `data`, so the selector stays usable after a failed load.
  readonly years = signal<number[]>([]);
  readonly exporting = signal(false);
  readonly exportError = signal<string | null>(null);

  readonly open = signal<{ kind: KpiListKind; row: KpiRow } | null>(null);
  readonly list = signal<KpiList | null>(null);
  readonly listError = signal<string | null>(null);
  readonly shown = signal(PAGE);

  readonly metrics: { key: 'p09' | 'p10'; title: string }[] = [
    { key: 'p09', title: 'KPI-P-09 · Faculty who published' },
    { key: 'p10', title: 'KPI-P-10 · Papers per faculty member' },
  ];

  /** The college total, or the only department of a head of department. */
  readonly total = computed(() => this.data()?.rows.at(-1) ?? null);
  readonly hasMarked = computed(() =>
    !!this.data()?.history.some(h => h.values.some(v => v.published_outside_faculty > 0)));
  readonly isEmpty = computed(() => !this.data()?.rows.some(r => r.department_id !== null));

  readonly peopleGroups = computed<{ title: string; people: KpiFacultyMember[] }[]>(() => {
    const l = this.list();
    return l?.published ? [
      { title: 'Published', people: l.published },
      { title: 'Did not publish', people: l.not_published ?? [] },
    ] : [];
  });
  readonly papers = computed<KpiPaper[]>(() => this.list()?.papers ?? []);
  readonly listTitle = computed(() => {
    const o = this.open(), year = this.data()?.year;
    if (!o) return '';
    return {
      p09: `KPI-P-09 · Faculty who published in ${year}`,
      p10: `KPI-P-10 · Papers in ${year}`,
      p11: 'KPI-P-11 · Journal papers of all years and their citations',
      all: `All official papers in ${year}`,
    }[o.kind];
  });

  private summaryRequest?: Subscription;
  private listRequest?: Subscription;

  ngOnInit() {
    this.load(null);
  }

  load(year: number | null) {
    this.summaryRequest?.unsubscribe();
    this.closeList();
    this.year.set(year);
    this.data.set(null);
    this.error.set(null);
    this.exportError.set(null);
    this.loading.set(true);
    this.summaryRequest = this.api.summary(year).subscribe({
      next: d => {
        this.data.set(d);
        this.year.set(d.year);
        this.years.set(d.years);
        this.loading.set(false);
      },
      error: e => {
        this.error.set(e?.error?.error || 'Could not load the KPIs. Please try again.');
        this.loading.set(false);
      },
    });
  }

  openList(kind: KpiListKind, row: KpiRow) {
    this.listRequest?.unsubscribe();
    this.open.set({ kind, row });
    this.list.set(null);
    this.listError.set(null);
    this.shown.set(PAGE);
    this.listRequest = this.api.list(kind, this.data()!.year, row.department_id).subscribe({
      next: l => this.list.set(l),
      error: e => this.listError.set(e?.error?.error || 'Could not load this list. Please try again.'),
    });
  }

  @HostListener('document:keydown.escape')
  closeList() {
    this.listRequest?.unsubscribe();
    this.open.set(null);
  }

  showMore() {
    this.shown.update(n => n + PAGE);
  }

  exportExcel() {
    const year = this.data()?.year;
    if (!year || this.exporting()) return;
    this.exporting.set(true);
    this.exportError.set(null);
    this.api.exportExcel(year).subscribe({
      next: blob => {
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `accreditation_kpis_${year}.xlsx`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
        this.exporting.set(false);
      },
      error: () => {
        this.exportError.set('Could not create the Excel file. Please try again.');
        this.exporting.set(false);
      },
    });
  }

  percent(value: number): string {
    return `${value.toFixed(1)}%`;
  }

  count(value: number): string {
    return value.toLocaleString('en-US');
  }

  historyText(value: KpiHistoryValue, key: 'p09' | 'p10'): string {
    const text = key === 'p09' ? this.percent(value.p09) : value.p10.toFixed(2);
    return value.published_outside_faculty > 0 ? `${text}*` : text;
  }
}
