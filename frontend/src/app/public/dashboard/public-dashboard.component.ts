// Read-only, single-page overview of the college's research output:
// hero KPIs, department cards, a yearly trend chart, and a filterable
// researcher list. No login chrome, no admin actions.
import {
  Component, OnInit, signal, computed, linkedSignal, inject, ViewChild,
  ElementRef, AfterViewInit, DestroyRef,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { CommonModule } from '@angular/common';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { FormsModule } from '@angular/forms';
import { Subscription, forkJoin } from 'rxjs';
import { Chart, registerables } from 'chart.js';
import {
  PublicApiService, OverviewResponse, DepartmentSummary,
  ResearcherSummary, TrendPoint, KpisResponse,
} from '../services/public-api.service';
import { researcherPrimaryName } from '../../shared/utils/researcher-name';
import { yearRange } from '../../shared/utils/year-range';
import { LoadErrorComponent, ServerWaitComponent } from '../../shared/load-state/load-state.component';
import { COLLEGE_NAME } from '../../core/college';
import { RANK_OPTIONS, rankLabel } from '../../shared/utils/rank-label';

Chart.register(...registerables);

type SortKey = 'name' | 'department' | 'rank' | 'papers' | 'citations';

@Component({
  selector: 'app-public-dashboard',
  standalone: true,
  imports: [CommonModule, RouterLink, FormsModule, LoadErrorComponent, ServerWaitComponent],
  template: `
    <div class="min-h-screen bg-white">
      <!-- Header -->
      <header class="border-b border-gray-100 bg-gradient-to-b from-gray-50/50 to-white">
        <div class="max-w-7xl mx-auto px-6 py-12 flex items-start justify-between gap-4">
          <div>
            <h1 class="text-2xl md:text-3xl font-semibold text-gray-900 tracking-tight">
              {{ collegeName }}
            </h1>
            <p class="mt-2 text-sm text-gray-500">
              Research Output Dashboard
              @if (scopeYears()) { <span class="ml-2 text-gray-400">· {{ scopeYears() }}</span> }
            </p>

            <!-- Year filter + export -->
            <div class="mt-4 flex flex-wrap items-center gap-3">
              <div *ngIf="dashboardYears().length" class="inline-flex items-center gap-1 p-1 rounded-xl bg-gray-100">
                <button *ngFor="let opt of yearOptions()"
                        type="button"
                        (click)="setGlobalYear(opt.value)"
                        class="px-4 py-1.5 rounded-lg text-sm font-medium whitespace-nowrap transition-all"
                        [ngClass]="globalYear() === opt.value
                          ? 'bg-white text-gray-900 shadow-sm'
                          : 'text-gray-500 hover:text-gray-900'">
                  {{ opt.label }}
                </button>
              </div>

              <button (click)="openExportModal()" [disabled]="!dashboardYears().length"
                 class="disabled:opacity-50 inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-sm font-medium shadow-sm hover:shadow-md transition-all whitespace-nowrap">
                <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M4 16v2a2 2 0 002 2h12a2 2 0 002-2v-2M7 10l5 5 5-5M12 15V3"/>
                </svg>
                Export Excel
              </button>
            </div>
          </div>

          <!-- Logo, top-right -->
          <img src="litrix-logo.png"
               alt="Litrix"
               class="h-14 md:h-16 w-auto select-none shrink-0"
               draggable="false" />
        </div>
      </header>

      @if (status() === 'loading') {
        <section class="max-w-7xl mx-auto px-6 py-14">
          <app-server-wait class="block mb-6" />
          <div aria-hidden="true" class="animate-pulse">
            <div class="grid grid-cols-2 md:grid-cols-4 gap-4 md:gap-6">
              @for (i of [1, 2, 3, 4]; track i) { <div class="h-40 rounded-2xl bg-gray-100"></div> }
            </div>
            <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6 mt-16">
              @for (i of [1, 2, 3, 4]; track i) { <div class="h-56 rounded-2xl bg-gray-100"></div> }
            </div>
            <div class="mt-16 space-y-3">
              @for (i of [1, 2, 3, 4, 5]; track i) { <div class="h-14 rounded-xl bg-gray-100"></div> }
            </div>
          </div>
        </section>
      }
      @if (loadFailed()) {
        <app-load-error class="block max-w-3xl mx-auto px-6 py-14" (retry)="load()"
                        message="Could not load the dashboard." />
      }

      <!-- Hidden, not removed, so the chart keeps its canvas. -->
      <div [hidden]="status() !== 'ready'">
      <!-- Hero KPIs -->
      <section class="max-w-7xl mx-auto px-6 py-14">
        <div class="grid grid-cols-2 md:grid-cols-4 gap-4 md:gap-6">
          <div *ngFor="let kpi of kpiCards()"
               class="rounded-2xl bg-gradient-to-br from-gray-50 to-white border border-gray-100 p-6 md:p-8 hover:shadow-md transition-shadow">
            <p class="text-xs font-semibold text-gray-500 uppercase tracking-wider">
              {{ kpi.label }}
            </p>
            <p class="mt-4 text-4xl md:text-5xl font-semibold text-gray-900 tracking-tight">
              {{ kpi.value | number }}
            </p>
            <p class="mt-2 text-xs text-gray-400">{{ kpi.sub }}</p>
          </div>
        </div>

        <!-- Independent data-quality note: papers whose Al-Baha affiliation is
             not yet verified. NOT counted in "Papers" above, so the headline
             stays confirmed-only and defensible. -->
        @if ((overview()?.pending_review ?? 0) > 0) {
          <div class="mt-6 flex items-center gap-3 rounded-xl bg-amber-50 border border-amber-200 px-5 py-3 text-sm text-amber-800">
            <span class="inline-flex items-center justify-center w-6 h-6 rounded-full bg-amber-100 text-amber-700 font-semibold shrink-0">!</span>
            <span>
              <span class="font-semibold">{{ overview()?.pending_review | number }}</span>
              publications pending affiliation verification
              <span class="text-amber-600">not included in the totals above.</span>
            </span>
          </div>
        }
      </section>

      <!-- Departments -->
      <section class="max-w-7xl mx-auto px-6 py-12">
        <h2 class="text-2xl font-semibold text-gray-900">Departments</h2>
        <p class="mt-1 mb-8 text-sm text-gray-500">Papers published in {{ scopeYears() }} and their citations to date</p>
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
          <div *ngFor="let d of departments()"
               class="rounded-2xl border border-gray-100 p-6 hover:shadow-lg hover:border-indigo-100 hover:-translate-y-0.5 transition-all cursor-pointer group"
               (click)="filterByDepartment(d.department_id)">
            <h3 class="text-lg font-semibold text-gray-900 mb-5 min-h-[3.5rem] group-hover:text-indigo-700 transition-colors">
              {{ d.department_name }}
            </h3>
            <div class="space-y-3">
              <div class="flex justify-between items-baseline">
                <span class="text-sm text-gray-500">Researchers</span>
                <span class="font-semibold text-gray-900 text-lg">{{ d.researchers_count }}</span>
              </div>
              <div class="flex justify-between items-baseline">
                <span class="text-sm text-gray-500">Publications</span>
                <span class="font-semibold text-gray-900 text-lg">{{ d.papers_count | number }}</span>
              </div>
              <div class="flex justify-between items-baseline">
                <span class="text-sm text-gray-500">Q1 Papers</span>
                <span class="font-semibold text-indigo-600 text-lg">{{ d.q1_papers | number }}</span>
              </div>
              <div class="flex justify-between items-baseline">
                <span class="text-sm text-gray-500">Citations</span>
                <span class="font-semibold text-gray-900 text-lg">{{ d.total_citations | number }}</span>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- Performance metrics - hidden for now; flip [hidden]="true" to show. -->
      <section [hidden]="true" class="max-w-7xl mx-auto px-6 py-12">
        <div class="mb-8">
          <h2 class="text-2xl font-semibold text-gray-900">Performance Metrics</h2>
          <p class="mt-1 text-sm text-gray-500">
            Academic KPIs (NCAAA-style) - scoped by the year filter above.
          </p>
        </div>

        <div class="grid grid-cols-1 md:grid-cols-3 gap-4 md:gap-6">
          <!-- % faculty published -->
          <div *ngIf="kpis() as k" class="rounded-2xl border border-gray-100 p-6 md:p-8">
            <div class="flex items-center justify-between">
              <p class="text-sm font-medium text-gray-500 uppercase tracking-wider">
                {{ k.kpi_13_percent_faculty_published.label }}
              </p>
              <span class="text-xs font-mono text-gray-300" title="Scope: selected year">KPI-I-13 · {{ k.year }}</span>
            </div>
            <p class="mt-4 text-5xl font-semibold text-indigo-600 tracking-tight">
              {{ k.kpi_13_percent_faculty_published.value }}%
            </p>
            <div class="mt-4 h-2 rounded-full bg-gray-100 overflow-hidden">
              <div class="h-full bg-indigo-500 transition-all duration-700"
                   [style.width.%]="k.kpi_13_percent_faculty_published.value"></div>
            </div>
            <p class="mt-3 text-sm text-gray-500">
              {{ k.kpi_13_percent_faculty_published.published_count }}
              of {{ k.kpi_13_percent_faculty_published.total_faculty }} faculty published in {{ k.year }}
            </p>
          </div>

          <!-- Avg publications per faculty -->
          <div *ngIf="kpis() as k" class="rounded-2xl border border-gray-100 p-6 md:p-8">
            <div class="flex items-center justify-between">
              <p class="text-sm font-medium text-gray-500 uppercase tracking-wider">
                {{ k.kpi_14_avg_publications_per_faculty.label }}
              </p>
              <span class="text-xs font-mono text-gray-300" title="Scope: selected year">KPI-I-14 · {{ k.year }}</span>
            </div>
            <p class="mt-4 text-5xl font-semibold text-teal-600 tracking-tight">
              {{ k.kpi_14_avg_publications_per_faculty.value }}
            </p>
            <div class="mt-4 h-2 rounded-full bg-gray-100 overflow-hidden">
              <!-- 5 pubs/faculty fills the bar -->
              <div class="h-full bg-teal-500 transition-all duration-700"
                   [style.width.%]="kpiBarWidth(k.kpi_14_avg_publications_per_faculty.value, 5)"></div>
            </div>
            <p class="mt-3 text-sm text-gray-500">
              {{ k.kpi_14_avg_publications_per_faculty.total_publications | number }} publications
              ÷ {{ k.kpi_14_avg_publications_per_faculty.total_faculty }} faculty
            </p>
          </div>

          <!-- Avg citations per publication - lifetime (NCAAA standard) -->
          <div *ngIf="kpis() as k" class="rounded-2xl border border-gray-100 p-6 md:p-8">
            <div class="flex items-center justify-between">
              <p class="text-sm font-medium text-gray-500 uppercase tracking-wider">
                {{ k.kpi_15_avg_citations_per_publication.label }}
              </p>
              <span class="text-xs font-mono text-gray-300"
                    title="Lifetime metric - citations accumulate over years, so we measure across all publication years for a realistic average.">
                KPI-I-15 · Lifetime
              </span>
            </div>
            <p class="mt-4 text-5xl font-semibold text-amber-600 tracking-tight">
              {{ k.kpi_15_avg_citations_per_publication.value }}
            </p>
            <div class="mt-4 h-2 rounded-full bg-gray-100 overflow-hidden">
              <!-- 50 cites/pub fills the bar -->
              <div class="h-full bg-amber-500 transition-all duration-700"
                   [style.width.%]="kpiBarWidth(k.kpi_15_avg_citations_per_publication.value, 50)"></div>
            </div>
            <p class="mt-3 text-sm text-gray-500">
              {{ k.kpi_15_avg_citations_per_publication.total_citations | number }} citations
              ÷ {{ k.kpi_15_avg_citations_per_publication.total_publications | number }} publications
            </p>
          </div>
        </div>

        <!-- Loading shimmer (stops on fetch failure) -->
        <div *ngIf="!kpis() && !loadFailed()" class="grid grid-cols-1 md:grid-cols-3 gap-6">
          <div *ngFor="let i of [1,2,3]" class="rounded-2xl border border-gray-100 p-8 animate-pulse">
            <div class="h-4 bg-gray-100 rounded w-2/3 mb-4"></div>
            <div class="h-12 bg-gray-100 rounded w-1/2 mb-4"></div>
            <div class="h-2 bg-gray-100 rounded w-full"></div>
          </div>
        </div>
      </section>

      <!-- Trend chart -->
      <section class="max-w-7xl mx-auto px-6 py-12">
        <h2 class="text-2xl font-semibold text-gray-900 mb-6">Publications by Year</h2>
        <div class="rounded-2xl border border-gray-100 p-6 h-80 relative">
          <canvas #trendCanvas></canvas>
        </div>
      </section>

      <!-- Researchers -->
      <section class="max-w-7xl mx-auto px-6 py-12">
        <div class="flex flex-col md:flex-row md:items-center md:justify-between mb-8 gap-4">
          <div>
            <h2 class="text-2xl font-semibold text-gray-900">Researchers</h2>
            <p class="mt-1 text-sm text-gray-500">Papers published in {{ scopeYears() }} and their citations to date</p>
          </div>
          <div class="flex flex-col sm:flex-row sm:items-center gap-3">
            <input type="search" aria-label="Search researchers" placeholder="Search by name"
                   [ngModel]="researcherSearch()" (ngModelChange)="researcherSearch.set($event)"
                   class="h-10 w-full sm:w-56 rounded-lg border border-gray-200 px-3 text-sm focus:ring-2 focus:ring-indigo-500 focus:border-transparent" />
            <select aria-label="Department" [ngModel]="selectedDepartmentId()"
                    (ngModelChange)="setDepartmentFilter($event)"
                    class="h-10 rounded-lg border border-gray-200 px-3 text-sm focus:ring-2 focus:ring-indigo-500 focus:border-transparent">
              <option [ngValue]="null">All Departments</option>
              <option *ngFor="let d of departments()" [ngValue]="d.department_id">
                {{ d.department_name }}
              </option>
            </select>
          </div>
        </div>

        <div class="rounded-2xl border border-gray-100 overflow-x-auto">
          <table class="w-full">
            <thead class="bg-gray-50">
              <tr>
                @for (c of columns; track c.key) {
                  <th scope="col" class="px-6 py-2 text-xs font-medium text-gray-500 uppercase tracking-wider"
                      [class.text-right]="c.number" [class.text-left]="!c.number" [attr.aria-sort]="sortState(c.key)">
                    <button type="button" (click)="sortBy(c.key)"
                            class="min-h-9 inline-flex items-center gap-1 uppercase tracking-wider hover:text-gray-900">
                      {{ c.label }}
                      <span aria-hidden="true" class="w-3 text-gray-400">{{
                        sortState(c.key) === 'ascending' ? '↑' : sortState(c.key) === 'descending' ? '↓' : '' }}</span>
                    </button>
                  </th>
                }
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr *ngFor="let r of shownResearchers()"
                  [routerLink]="['/public', tenantSlug(), 'researcher', r.litrix_id]"
                  class="hover:bg-indigo-50/30 cursor-pointer transition-colors group">
                <td class="px-6 py-4">
                  <div class="flex items-center gap-3">
                    <img *ngIf="r.photo_url" [src]="r.photo_url" alt=""
                         referrerpolicy="no-referrer"
                         class="w-9 h-9 rounded-full object-cover flex-shrink-0 ring-1 ring-gray-100" />
                    <div *ngIf="!r.photo_url"
                         class="w-9 h-9 rounded-full bg-gray-900 text-white text-xs font-semibold
                                flex items-center justify-center flex-shrink-0">
                      {{ initials(primaryName(r)) }}
                    </div>
                    <div class="min-w-0">
                      <p class="font-medium text-gray-900 group-hover:text-indigo-700 transition-colors truncate" dir="auto">
                        {{ primaryName(r) }}
                      </p>
                      <p class="text-xs text-gray-400 font-mono mt-0.5">{{ r.litrix_id }}</p>
                    </div>
                  </div>
                </td>
                <td class="px-6 py-4 text-sm text-gray-700">
                  {{ r.department_name || '-' }}
                </td>
                <td class="px-6 py-4 text-sm text-gray-500">
                  {{ rankLabel(r.academic_rank) }}
                </td>
                <td class="px-6 py-4 text-right font-semibold text-gray-900">
                  {{ r.total_papers | number }}
                </td>
                <td class="px-6 py-4 text-right text-gray-700">
                  {{ r.total_citations | number }}
                </td>
              </tr>
            </tbody>
          </table>
          <div *ngIf="filteredResearchers().length === 0" class="p-12 text-center text-gray-400">
            No researchers found for this filter.
          </div>
        </div>
        <div class="mt-4 text-sm text-gray-500 text-center">
          Showing {{ shownResearchers().length }} of {{ filteredResearchers().length }} researchers
          @if (shownResearchers().length < filteredResearchers().length) {
            <button type="button" (click)="showMoreResearchers()"
                    class="block mx-auto mt-2 min-h-10 px-5 rounded-full font-medium text-indigo-600 hover:bg-indigo-50 transition-colors">
              Show more
            </button>
          }
        </div>
      </section>

      </div>

      <!-- Footer -->
      <footer class="border-t border-gray-100 mt-16">
        <div class="max-w-7xl mx-auto px-6 py-8 text-center text-sm text-gray-400">
          Litrix Research Analytics · {{ collegeName }} · Al-Baha University
        </div>
      </footer>

      <!-- Export modal -->
      <div *ngIf="exportModalOpen()"
           class="fixed inset-0 z-50 flex items-center justify-center px-4 py-8"
           (click)="closeExportModal()">
        <div class="absolute inset-0 bg-gray-900/60 backdrop-blur-sm"></div>

        <div class="relative bg-white rounded-3xl shadow-2xl max-w-lg w-full overflow-hidden"
             (click)="$event.stopPropagation()">
          <button (click)="closeExportModal()"
                  class="absolute top-4 right-4 w-9 h-9 rounded-full bg-gray-100 hover:bg-gray-200 flex items-center justify-center text-gray-500 transition-colors"
                  aria-label="Close">✕</button>

          <div class="p-8">
            <h2 class="text-2xl font-semibold text-gray-900 tracking-tight">Export to Excel</h2>
            <p class="mt-1 text-sm text-gray-500">Pick the years and sheets you want to include.</p>

            <!-- Years -->
            <div class="mt-6">
              <p class="text-xs font-semibold text-gray-500 uppercase tracking-wider mb-3">Years</p>
              <div class="flex flex-wrap gap-2">
                <button *ngFor="let y of dashboardYears()"
                        type="button"
                        (click)="toggleExportYear(y)"
                        class="px-4 py-2 rounded-xl border transition-all text-sm font-medium"
                        [ngClass]="exportYears().includes(y)
                          ? 'bg-indigo-600 text-white border-indigo-600 shadow-sm'
                          : 'bg-white text-gray-700 border-gray-200 hover:border-indigo-300'">
                  {{ y }}
                </button>
              </div>
            </div>

            <!-- Sheets -->
            <div class="mt-6">
              <p class="text-xs font-semibold text-gray-500 uppercase tracking-wider mb-3">Sheets</p>
              <div class="space-y-2">
                <label *ngFor="let s of exportSheetOptions"
                       class="flex items-center gap-3 p-3 rounded-xl border border-gray-100 hover:bg-gray-50 cursor-pointer transition-colors">
                  <input type="checkbox"
                         [checked]="exportSheets().includes(s.id)"
                         (change)="toggleExportSheet(s.id)"
                         class="w-4 h-4 rounded text-indigo-600 focus:ring-indigo-500 border-gray-300">
                  <div class="flex-1">
                    <p class="text-sm font-medium text-gray-900">{{ s.label }}</p>
                    <p class="text-xs text-gray-500">{{ s.description }}</p>
                  </div>
                </label>
              </div>
            </div>

            <!-- Actions -->
            <div class="mt-8 flex items-center justify-end gap-3">
              <button (click)="closeExportModal()"
                      class="px-5 py-2.5 rounded-xl text-sm font-medium text-gray-600 hover:bg-gray-100 transition-colors">
                Cancel
              </button>
              <button (click)="downloadExport()"
                      [disabled]="!exportIsValid()"
                      class="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-indigo-600 hover:bg-indigo-700 disabled:bg-gray-300 disabled:cursor-not-allowed text-white text-sm font-medium shadow-sm transition-all">
                <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M4 16v2a2 2 0 002 2h12a2 2 0 002-2v-2M7 10l5 5 5-5M12 15V3"/>
                </svg>
                Download
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  `,
})
export class PublicDashboardComponent implements OnInit, AfterViewInit {
  private readonly api = inject(PublicApiService);
  private readonly route = inject(ActivatedRoute);
  private readonly destroyRef = inject(DestroyRef);

  readonly rankLabel = rankLabel;
  readonly collegeName = COLLEGE_NAME;

  // --- state (signals) -----------------------------------------------
  readonly overview = signal<OverviewResponse | null>(null);
  readonly departments = signal<DepartmentSummary[]>([]);
  readonly researchers = signal<ResearcherSummary[]>([]);
  readonly trendData = signal<TrendPoint[]>([]);
  readonly selectedDepartmentId = signal<number | null>(null);
  // No default - an empty slug means "no tenant resolved yet / none given",
  // never a particular university.
  readonly tenantSlug = signal<string>('');

  // Year filter driving Overview/Departments/Researchers/KPIs. The years come
  // from the server (DASHBOARD_YEARS in public_views.py).
  readonly globalYear = signal<number | 'all'>('all');
  readonly dashboardYears = signal<number[]>([]);
  readonly yearOptions = computed<{ label: string; value: number | 'all' }[]>(() => [
    { label: yearRange(this.dashboardYears()), value: 'all' },
    ...this.dashboardYears().map(y => ({ label: String(y), value: y })),
  ]);
  /** The years behind every number on the page: "2025-2026" or "2026". */
  readonly scopeYears = computed(() => {
    const y = this.globalYear();
    return y === 'all' ? yearRange(this.dashboardYears()) : String(y);
  });

  readonly kpis = signal<KpisResponse | null>(null);

  /** One state for the whole page: an empty section is only shown after a successful answer. */
  readonly status = signal<'loading' | 'ready' | 'failed'>('loading');
  readonly loadFailed = computed(() => this.status() === 'failed');
  private request?: Subscription;
  private kpisRequest?: Subscription;

  // ---- Export modal state ------------------------------------------
  readonly exportModalOpen = signal<boolean>(false);
  readonly exportYears = signal<number[]>([]);
  readonly exportSheets = signal<string[]>(
    ['overview', 'summary', 'departments', 'researchers', 'journals', 'conferences'],
  );
  // Same labels and order as the admin export's sheet menu.
  readonly exportSheetOptions = [
    {
      id: 'overview',
      label: 'Overview',
      description: 'KPI snapshot - researchers, publications, citations, h-index',
    },
    {
      id: 'summary',
      label: 'Summary (per year)',
      description: 'Year-by-year totals with Q1-Q4 breakdown',
    },
    {
      id: 'departments',
      label: 'Departments (per year)',
      description: 'Per-department journal/conference split + Q1-Q4',
    },
    {
      id: 'researchers',
      label: 'Researchers',
      description: 'Faculty list with window + all-time + h-index',
    },
    {
      id: 'journals',
      label: 'Journals (per year)',
      description: 'Full journal paper details with quartile and IF',
    },
    {
      id: 'conferences',
      label: 'Conferences (per year)',
      description: 'Full conference paper details with indexing',
    },
  ];

  readonly exportIsValid = computed(
    () => this.exportYears().length > 0 && this.exportSheets().length > 0,
  );

  @ViewChild('trendCanvas') trendCanvas!: ElementRef<HTMLCanvasElement>;
  private trendChart: Chart | null = null;

  // --- derived --------------------------------------------------------
  readonly kpiCards = computed(() => {
    const o = this.overview();
    if (!o) return [];
    return [
      { label: 'Papers',      value: o.total_papers,      sub: `confirmed Al-Baha, ${this.scopeYears()}` },
      { label: 'Researchers', value: o.total_researchers, sub: 'active' },
      { label: 'Citations',   value: o.total_citations,   sub: 'of these papers, to date' },
      { label: 'Q1 Papers',   value: o.q1_papers,         sub: `top quartile, ${this.scopeYears()}` },
    ];
  });

  // --- researchers table ----------------------------------------------
  readonly columns: { key: SortKey; label: string; number?: boolean }[] = [
    { key: 'name', label: 'Name' },
    { key: 'department', label: 'Department' },
    { key: 'rank', label: 'Rank' },
    { key: 'papers', label: 'Papers', number: true },
    { key: 'citations', label: 'Citations', number: true },
  ];
  readonly researcherSearch = signal('');
  readonly sort = signal<{ key: SortKey; down: boolean }>({ key: 'papers', down: true });

  /** Numbers start with the highest, text with A. A second click turns it around. */
  sortBy(key: SortKey): void {
    const now = this.sort();
    this.sort.set({ key, down: now.key === key ? !now.down : key === 'papers' || key === 'citations' });
  }

  sortState(key: SortKey): 'ascending' | 'descending' | 'none' {
    const { key: sorted, down } = this.sort();
    return sorted !== key ? 'none' : down ? 'descending' : 'ascending';
  }

  private sortValue(r: ResearcherSummary, key: SortKey): string | number | null {
    switch (key) {
      case 'name':       return this.primaryName(r) || null;
      case 'department': return r.department_name;
      case 'papers':     return r.total_papers;
      case 'citations':  return r.total_citations;
      case 'rank': {     // from Professor down, not by letter
        const at = RANK_OPTIONS.indexOf(rankLabel(r.academic_rank));
        return at < 0 ? null : at;
      }
    }
  }

  readonly filteredResearchers = computed(() => {
    const did = this.selectedDepartmentId();
    const words = this.researcherSearch().toLowerCase().split(/\s+/).filter(Boolean);
    const { key, down } = this.sort();
    return this.researchers()
      .filter(r => did == null || r.department_id === did)
      .filter(r => {
        const text = `${this.primaryName(r)} ${r.full_name_ar ?? ''} ${r.litrix_id}`.toLowerCase();
        return words.every(w => text.includes(w));
      })
      .map(r => ({ r, value: this.sortValue(r, key) }))
      .sort((a, b) => {
        if (a.value === b.value) return 0;
        if (a.value === null) return 1;      // unknown values stay at the end
        if (b.value === null) return -1;
        const order = typeof a.value === 'number'
          ? a.value - (b.value as number) : a.value.localeCompare(b.value as string, 'en', { sensitivity: 'base' });
        return down ? -order : order;
      })
      .map(x => x.r);
  });

  private readonly RESEARCHERS_STEP = 25;
  /** Back to one step whenever the search, the filter or the order changes. */
  private readonly researcherLimit = linkedSignal({
    source: this.filteredResearchers, computation: () => this.RESEARCHERS_STEP,
  });
  readonly shownResearchers = computed(() => this.filteredResearchers().slice(0, this.researcherLimit()));

  showMoreResearchers(): void {
    this.researcherLimit.update(n => n + this.RESEARCHERS_STEP);
  }

  // Avatar fallback when a researcher has no Scholar photo.
  initials(name: string | null | undefined): string {
    return (name || '').split(/\s+/).slice(0, 2)
      .map((s) => s[0] || '').join('').toUpperCase() || '?';
  }

  primaryName(r: ResearcherSummary): string {
    return researcherPrimaryName(r);
  }

  // --- lifecycle ------------------------------------------------------
  // Subscribed, not a one-shot snapshot read: Angular's default
  // RouteReuseStrategy reuses this component when navigating between two
  // URLs that match the SAME route config (public/:tenantSlug/dashboard)
  // with only :tenantSlug differing - ngOnInit does NOT run again in that
  // case, only route.paramMap emits. Reading the slug once via
  // route.snapshot (as this used to) would leave the service pinned to the
  // first tenant forever, silently serving its cached data under a second
  // university's URL. Subscribing here instead re-resolves the tenant (and
  // wipes any previously-loaded data first) on every param change, whether
  // that's the initial load or a later in-place navigation.
  ngOnInit(): void {
    this.route.paramMap
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe((params) => {
        const tenantSlug = params.get('tenantSlug');
        // Always clear out whatever a PREVIOUS tenant may have loaded into
        // this same component instance before deciding what to do next -
        // never let it linger under a changed/invalid URL.
        this.trendData.set([]);
        this.dashboardYears.set([]);
        if (!tenantSlug) {
          // No :tenantSlug segment in the URL - there is no default
          // university to fall back to. Don't call the API at all.
          this.api.setTenantSlug(null);
          this.tenantSlug.set('');
          this.overview.set(null);
          this.departments.set([]);
          this.researchers.set([]);
          this.kpis.set(null);
          this.request?.unsubscribe();
          this.kpisRequest?.unsubscribe();
          this.status.set('failed');
          return;
        }
        this.api.setTenantSlug(tenantSlug);
        this.tenantSlug.set(tenantSlug);
        this.load();
      });
  }

  // Loads the page for the current globalYear - on init, on every year-pill
  // click and on Try again. A newer load cancels the older one.
  load(): void {
    const y = this.globalYear();
    this.request?.unsubscribe();
    this.overview.set(null);
    this.departments.set([]);
    this.researchers.set([]);
    this.kpis.set(null);
    this.status.set('loading');

    this.request = forkJoin({
      overview: this.api.overview(y),
      departments: this.api.departments(y),
      researchers: this.api.researchers(undefined, y),
      // The trend chart always shows every year - it's a comparison.
      trends: this.api.trends(),
    }).subscribe({
      next: (d) => {
        this.overview.set(d.overview);
        this.departments.set(d.departments.results);
        this.researchers.set(d.researchers.results);
        this.trendData.set(d.trends.results);
        this.dashboardYears.set(d.overview.dashboard_years ?? d.trends.results.map(t => t.year));
        this.status.set('ready');
        // After the section is visible, so the chart can measure itself.
        setTimeout(() => this.renderTrendChart());
      },
      error: () => this.status.set('failed'),
    });
    this.loadKpis();
  }

  setGlobalYear(value: number | 'all'): void {
    if (this.globalYear() === value) return;
    this.globalYear.set(value);
    this.load();
  }

  // ---- Export modal handlers ---------------------------------------
  openExportModal(): void {
    // Reset to all years/all sheets on open - remembering prior picks
    // tends to confuse more than it helps.
    this.exportYears.set([...this.dashboardYears()]);
    this.exportSheets.set(
      this.exportSheetOptions.map((o) => o.id),
    );
    this.exportModalOpen.set(true);
  }

  closeExportModal(): void {
    this.exportModalOpen.set(false);
  }

  toggleExportYear(year: number): void {
    const current = this.exportYears();
    this.exportYears.set(
      current.includes(year)
        ? current.filter((y) => y !== year)
        : [...current, year],
    );
  }

  toggleExportSheet(id: string): void {
    const current = this.exportSheets();
    this.exportSheets.set(
      current.includes(id)
        ? current.filter((s) => s !== id)
        : [...current, id],
    );
  }

  downloadExport(): void {
    if (!this.exportIsValid()) return;
    const url = this.api.exportExcelUrl(this.exportYears(), this.exportSheets());
    if (!url) return; // no tenant slug set - nothing to export
    // Programmatic <a> click so the download fires without navigating away.
    const a = document.createElement('a');
    a.href = url;
    a.target = '_blank';
    a.rel = 'noopener';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    this.closeExportModal();
  }

  // KPIs are per-year; without a year the backend uses the current one. Their
  // section is hidden, so a failure here must not hide the page.
  private loadKpis(): void {
    const g = this.globalYear();
    this.kpisRequest?.unsubscribe();
    this.kpisRequest = this.api.kpis(g === 'all' ? undefined : g).subscribe({
      next: (data) => this.kpis.set(data),
      error: () => {},
    });
  }

  // KPI value -> 0-100% bar width, capped at `max` so outliers don't
  // squash everything else.
  kpiBarWidth(value: number, max: number): number {
    if (!value || value <= 0) return 0;
    return Math.min(100, (value / max) * 100);
  }

  ngAfterViewInit(): void {
    // The chart needs both the data (from ngOnInit) and a ready canvas;
    // this hook covers the canvas side.
    this.renderTrendChart();
  }

  // --- actions --------------------------------------------------------
  setDepartmentFilter(id: number | null): void {
    this.selectedDepartmentId.set(id);
  }

  filterByDepartment(id: number): void {
    this.selectedDepartmentId.set(id);
    // Scroll down to the researcher list.
    setTimeout(() => {
      window.scrollBy({ top: 600, behavior: 'smooth' });
    }, 50);
  }

  // --- chart ----------------------------------------------------------
  private renderTrendChart(): void {
    const data = this.trendData();
    if (!this.trendCanvas || data.length === 0) return;

    if (this.trendChart) {
      this.trendChart.destroy();
    }
    this.trendChart = new Chart(this.trendCanvas.nativeElement, {
      type: 'bar',
      data: {
        labels: data.map((d) => d.year.toString()),
        datasets: [
          {
            label: 'Publications',
            data: data.map((d) => d.papers),
            // Two indigo shades alternating across the bars.
            backgroundColor: ['rgba(99, 102, 241, 0.85)', 'rgba(129, 140, 248, 0.85)'],
            borderRadius: 8,
            maxBarThickness: 120,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false, // the card sets the height
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: '#111827',
            padding: 10,
            titleFont: { size: 12, weight: 'normal' },
            bodyFont: { size: 13, weight: 'bold' },
            callbacks: {
              label: (ctx) => `${(ctx.parsed.y ?? 0).toLocaleString()} publications`,
            },
          },
        },
        scales: {
          x: {
            grid: { display: false },
            ticks: { font: { size: 13, weight: 'bold' }, color: '#374151' },
          },
          y: {
            beginAtZero: true,
            grid: { color: '#f3f4f6' },
            ticks: { font: { size: 11 }, color: '#9ca3af', stepSize: 50 },
          },
        },
      },
    });
  }
}
