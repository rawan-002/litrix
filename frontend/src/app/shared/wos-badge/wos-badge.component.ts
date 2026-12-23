import { ChangeDetectionStrategy, Component, Input } from '@angular/core';

export interface WosInfo {
  /** SCIE, SSCI, AHCI, ESCI, CPCI, BKCI. Can be empty when WoS lists the paper elsewhere. */
  indexes: string[];
  url: string;
}

/**
 * "Web of Science · SCIE" link to the record. Without a record it shows nothing:
 * our exports do not prove that a paper is not indexed.
 */
@Component({
  selector: 'app-wos-badge',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (wos; as w) {
      <a [href]="w.url" target="_blank" rel="noopener" (click)="$event.stopPropagation()"
         title="Open the Web of Science record"
         class="inline-flex items-center px-1.5 py-0.5 rounded border border-violet-200 bg-violet-50
                text-violet-800 text-[10px] font-medium whitespace-nowrap
                hover:border-violet-400 transition-colors">Web of Science{{ w.indexes.length ? ' · ' + w.indexes.join(', ') : '' }}</a>
    }
  `,
})
export class WosBadgeComponent {
  @Input() wos: WosInfo | null | undefined = null;
}
