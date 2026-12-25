import { ChangeDetectionStrategy, Component, Input } from '@angular/core';

/** Papers per SCImago quartile. A paper has one quartile, so these add up to the ranked total. */
export type QuartileBreakdown = Record<'Q1' | 'Q2' | 'Q3' | 'Q4', number>;

/** Q1-Q4 counts under a "SCImago Ranked" number, styled like app-wos-breakdown. A quartile with no papers is left out. */
@Component({
  selector: 'app-quartile-breakdown',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (parts.length) {
      <div class="text-ink-400 text-xs flex flex-wrap gap-x-2 gap-y-0.5">
        @for (p of parts; track p) { <span class="whitespace-nowrap">{{ p }}</span> }
      </div>
    }
  `,
})
export class QuartileBreakdownComponent {
  parts: string[] = [];

  @Input() set counts(value: QuartileBreakdown | null | undefined) {
    const order = ['Q1', 'Q2', 'Q3', 'Q4'] as const;
    this.parts = order.filter(k => value?.[k]).map(k => `${k} ${value![k].toLocaleString('en-US')}`);
  }
}
