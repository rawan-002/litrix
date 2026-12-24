import { ChangeDetectionStrategy, Component, Input } from '@angular/core';

/** Papers per index. A paper in two indexes is in both numbers. */
export type WosBreakdown = Record<'SCIE' | 'SSCI' | 'AHCI' | 'ESCI' | 'CPCI' | 'BKCI', number>;

/** "SCIE 362 · SSCI 33 · ESCI 88 · CPCI 134" under a Web of Science count. An index with no papers is left out. */
@Component({
  selector: 'app-wos-breakdown',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (parts.length) {
      <div class="text-ink-400 text-xs flex flex-wrap gap-x-2 gap-y-0.5"
           title="A paper can be in more than one index">
        @for (p of parts; track p) { <span class="whitespace-nowrap">{{ p }}</span> }
      </div>
    }
  `,
})
export class WosBreakdownComponent {
  parts: string[] = [];

  @Input() set counts(value: WosBreakdown | null | undefined) {
    const order = ['SCIE', 'SSCI', 'ESCI', 'CPCI', 'AHCI', 'BKCI'] as const;
    this.parts = order.filter(k => value?.[k]).map(k => `${k} ${value![k].toLocaleString('en-US')}`);
  }
}
