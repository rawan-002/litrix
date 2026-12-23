import { ChangeDetectionStrategy, Component, Input } from '@angular/core';

export interface WosEvidence {
  wosId: string;
  url: string;
  documentType: string | null;
  exportDate: string | null;
  members: { userId: number; member: string; printedName: string; addresses: string[] }[];
}

/** How Web of Science prints a member's name and address. For reviewers only. */
@Component({
  selector: 'app-wos-evidence',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (evidence; as e) {
      <div class="rounded-lg border border-violet-200 bg-violet-50 px-3 py-2 text-xs text-ink-700 break-words">
        <div class="font-medium text-violet-900">
          Web of Science address ·
          <a [href]="e.url" target="_blank" rel="noopener" class="font-mono font-normal hover:underline">{{ e.wosId }}</a>
        </div>
        @for (m of e.members; track m.userId) {
          <div class="mt-1.5">
            <span class="font-medium">{{ m.printedName }}</span>
            <span class="text-ink-500"> · our member <bdi>{{ m.member }}</bdi></span>
            @for (address of m.addresses; track $index) {
              <div class="mt-0.5">{{ address }}</div>
            }
          </div>
        } @empty {
          <div class="mt-1 text-ink-500">No printed address could be matched to one of our members.</div>
        }
      </div>
    }
  `,
})
export class WosEvidenceComponent {
  @Input() evidence: WosEvidence | null | undefined = null;
}
