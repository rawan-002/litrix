import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';

const COLOURS: Record<string, string> = {
  Q1: 'bg-emerald-100 text-emerald-800',
  Q2: 'bg-blue-100 text-blue-800',
  Q3: 'bg-amber-100 text-amber-800',
  Q4: 'bg-ink-200 text-ink-700',
};

/** The SCImago quartile of a paper, in the same colour on every page. Shows nothing without a quartile. */
@Component({
  selector: 'app-quartile-badge',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (quartile(); as q) {
      <span class="inline-flex items-center rounded px-1.5 py-0.5 text-xs font-semibold" [class]="colour()">{{ q }}</span>
    }
  `,
})
export class QuartileBadgeComponent {
  readonly quartile = input<string | null | undefined>(null);
  protected readonly colour = computed(() => COLOURS[this.quartile() ?? ''] ?? 'bg-ink-100 text-ink-600');
}
