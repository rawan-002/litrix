import { Component, ElementRef, HostListener, OnInit, computed, inject, signal, viewChild } from '@angular/core';
import { DatePipe } from '@angular/common';
import { RouterLink } from '@angular/router';
import { PaperDetailModalComponent } from '../../../components/paper-detail-modal/paper-detail-modal.component';
import {
  WosGroup, WosImportApiService, WosItem, WosOverview, WosPreview, WosResult,
} from './wos-import-api.service';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

const PAGE = 50;
const TOO_SLOW = 'The server took too long. Nothing was saved. Try again, or export fewer records per file.';
/** No answer from the server itself: the connection or a proxy gave up. */
const noAnswer = (e: any) => [0, 502, 503, 504].includes(e?.status);

@Component({
  selector: 'app-wos-import',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, DatePipe, RouterLink, PaperDetailModalComponent],
  templateUrl: './wos-import.component.html',
})
export class WosImportComponent implements OnInit {
  private readonly api = inject(WosImportApiService);
  private readonly fileInput = viewChild<ElementRef<HTMLInputElement>>('fileInput');
  private readonly results = viewChild<ElementRef<HTMLElement>>('results');

  readonly groups: { key: WosGroup; title: string; text: string }[] = [
    { key: 'stored', title: 'Already in Litrix', text: 'These papers are stored. The import only adds what is listed. Years, citations and member links never change.' },
    { key: 'ready', title: 'New and ready', text: 'A member is proven by ResearcherID or ORCID, and their own printed address is Al-Baha. These papers become official.' },
    { key: 'review', title: 'New, needs review', text: 'Not selected by default. A selected paper goes to Author Reconciliation: not linked and not official until someone decides.' },
    { key: 'skipped', title: 'Not imported', text: 'These records are never imported. The reason is shown for each one.' },
  ];

  readonly overview = signal<WosOverview | null>(null);
  readonly overviewError = signal(false);

  readonly files = signal<File[]>([]);
  readonly loading = signal(false);
  readonly error = signal<string | null>(null);
  readonly preview = signal<WosPreview | null>(null);

  readonly group = signal<WosGroup>('ready');
  readonly search = signal('');
  readonly shown = signal(PAGE);
  readonly selected = signal<ReadonlySet<string>>(new Set());

  readonly exporting = signal(false);
  readonly confirming = signal(false);
  readonly importing = signal(false);
  readonly importError = signal<string | null>(null);
  /** Litrix is not, or may not be, what the preview showed: a new preview is needed. */
  readonly outdated = signal<{ message: string; titles: string[] } | null>(null);
  readonly result = signal<WosResult | null>(null);
  readonly openPaper = signal<number | null>(null);

  readonly current = computed(() => this.groups.find(g => g.key === this.group())!);
  readonly found = computed(() => {
    const words = this.search().trim().toLowerCase().split(/\s+/).filter(Boolean);
    return (this.preview()?.items ?? []).filter(i => {
      if (i.group !== this.group()) return false;
      if (!words.length) return true;
      const text = [i.title, i.journal, i.doi, i.id, i.year, i.paper?.paperId, ...i.authors,
        ...i.members.map(m => m.name)].join(' ').toLowerCase();
      return words.every(w => text.includes(w));
    });
  });
  readonly visible = computed(() => this.found().slice(0, this.shown()));
  readonly foundSelectable = computed(() => this.found().filter(i => i.selectable));
  readonly allFoundSelected = computed(() =>
    this.foundSelectable().length > 0 && this.foundSelectable().every(i => this.selected().has(i.id)));
  readonly chosen = computed(() => (this.preview()?.items ?? []).filter(i => this.selected().has(i.id)));
  readonly chosenCounts = computed(() => {
    const count = (g: WosGroup) => this.chosen().filter(i => i.group === g).length;
    return { ready: count('ready'), stored: count('stored'), review: count('review') };
  });

  ngOnInit() {
    this.loadOverview();
  }

  loadOverview() {
    this.overviewError.set(false);
    this.api.overview().subscribe({
      next: o => this.overview.set(o),
      error: () => this.overviewError.set(true),
    });
  }

  choose(list: FileList | null) {
    if (!list?.length || this.loading() || this.importing()) return;
    const files = Array.from(list);
    this.reset();
    this.files.set(files);
    this.createPreview();
  }

  /** Forget the files and everything shown about them. */
  reset() {
    this.files.set([]);
    this.error.set(null);
    this.preview.set(null);
    this.result.set(null);
    this.clearImportState();
    const input = this.fileInput()?.nativeElement;
    if (input) input.value = '';        // so the same file can be chosen again
  }

  createPreview() {
    this.error.set(null);
    this.preview.set(null);
    this.clearImportState();
    this.loading.set(true);
    this.api.preview(this.files()).subscribe({
      next: p => {
        this.preview.set(p);
        this.selected.set(new Set(p.items.filter(i => i.selectable && i.group !== 'review').map(i => i.id)));
        this.showGroup((['ready', 'stored', 'review', 'skipped'] as WosGroup[]).find(g => p.counts[g]) ?? 'ready');
        this.loading.set(false);
      },
      error: e => {
        this.error.set(noAnswer(e) ? TOO_SLOW : this.message(e, 'Could not read the files. Please try again.'));
        this.loading.set(false);
      },
    });
  }

  showGroup(group: WosGroup) {
    this.group.set(group);
    this.shown.set(PAGE);
  }

  setSearch(text: string) {
    this.search.set(text);
    this.shown.set(PAGE);
  }

  showMore() {
    this.shown.update(n => n + PAGE);
  }

  toggle(item: WosItem) {
    const next = new Set(this.selected());
    if (!next.delete(item.id)) next.add(item.id);
    this.selected.set(next);
  }

  /** Every record found in this group, also those further down the list. */
  toggleAll() {
    const all = this.allFoundSelected();
    const next = new Set(this.selected());
    this.foundSelectable().forEach(i => all ? next.delete(i.id) : next.add(i.id));
    this.selected.set(next);
  }

  exportExcel() {
    if (this.exporting()) return;
    this.exporting.set(true);
    this.importError.set(null);
    this.api.exportExcel(this.files()).subscribe({
      next: blob => {
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = 'web_of_science_preview.xlsx';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
        this.exporting.set(false);
      },
      error: e => {
        this.importError.set(noAnswer(e) ? TOO_SLOW : 'Could not create the Excel file. Please try again.');
        this.exporting.set(false);
      },
    });
  }

  askToImport() {
    this.importError.set(null);
    this.confirming.set(true);
  }

  @HostListener('document:keydown.escape')
  closeConfirm() {
    if (!this.importing()) this.confirming.set(false);
  }

  runImport() {
    if (this.importing()) return;
    this.importing.set(true);
    this.api.import(this.files(), this.chosen()).subscribe({
      next: r => {
        this.reset();
        this.result.set(r);
        this.importing.set(false);
        this.loadOverview();
        setTimeout(() => this.results()?.nativeElement.focus());
      },
      error: e => {
        this.importing.set(false);
        this.confirming.set(false);
        if (e?.error?.error === 'preview_changed') {
          this.outdated.set({ message: e.error.message, titles: e.error.titles ?? [] });
        } else if (noAnswer(e)) {       // the import may have finished
          this.outdated.set({ message: 'No answer from the server. Create a new preview to see what was saved.', titles: [] });
        } else {
          this.importError.set(this.message(e, 'The import failed and nothing was saved. Please try again.'));
        }
      },
    });
  }

  resultPapers(r: WosResult, group: WosGroup) {
    return r.papers.filter(p => p.group === group);
  }

  authors(item: WosItem): string {
    const more = item.authorCount - item.authors.length;
    return item.authors.join('; ') + (more > 0 ? `; and ${more} more` : '');
  }

  count(value: number): string {
    return value.toLocaleString('en-US');
  }

  private clearImportState() {
    this.search.set('');
    this.selected.set(new Set());
    this.confirming.set(false);
    this.importError.set(null);
    this.outdated.set(null);
  }

  private message(e: any, fallback: string): string {
    return e?.error?.message || (typeof e?.error?.error === 'string' ? e.error.error : '') || fallback;
  }
}
