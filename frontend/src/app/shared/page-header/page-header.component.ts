import { ChangeDetectionStrategy, Component, input } from '@angular/core';

/** The top of every page: title, one line of help, actions on the right.
 *  Help with markup goes in an element with the `help` attribute. */
@Component({
  selector: 'app-page-header',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  host: { class: 'block' },
  template: `
    <header class="mb-6 flex flex-wrap items-end justify-between gap-x-6 gap-y-4">
      <div class="min-w-0">
        <h1 class="text-2xl font-semibold text-ink-900 tracking-tight break-words" dir="auto">{{ heading() }}</h1>
        <p class="mt-1 max-w-3xl text-sm text-ink-500">{{ help() }}<ng-content select="[help]" /></p>
      </div>
      <div class="flex min-w-0 flex-wrap items-center gap-2 empty:hidden"><ng-content /></div>
    </header>
  `,
})
export class PageHeaderComponent {
  readonly heading = input.required<string>();
  readonly help = input('');
}
