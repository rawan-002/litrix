import {
  ChangeDetectionStrategy, Component, EventEmitter, Input, OnDestroy, Output, booleanAttribute, input, signal,
} from '@angular/core';

const SLOW_AFTER_MS = 5000;

/** The free server sleeps, and the first answer can take a minute, so this
 *  explains a long wait. Part of <app-loading>. */
@Component({
  selector: 'app-server-wait',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <p role="status" class="text-sm text-ink-500 text-center" [class.sr-only]="!slow() && !visible()">
      {{ slow() ? 'Starting the server, this can take up to a minute' : 'Loading…' }}
    </p>
  `,
})
export class ServerWaitComponent implements OnDestroy {
  readonly visible = input(false);
  readonly slow = signal(false);
  private readonly timer = setTimeout(() => this.slow.set(true), SLOW_AFTER_MS);

  ngOnDestroy(): void {
    clearTimeout(this.timer);
  }
}

/** What a page or a panel shows while it waits. `cards` for dashboards, `inline` inside a card. */
@Component({
  selector: 'app-loading',
  standalone: true,
  imports: [ServerWaitComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  host: { class: 'block' },
  template: `
    @if (kind() === 'inline') {
      <app-server-wait class="block py-6" [visible]="true" />
    } @else {
      <app-server-wait class="block mb-4" />
      <div aria-hidden="true" class="animate-pulse">
        @if (kind() === 'cards') {
          <div class="mb-6 grid grid-cols-2 gap-4 md:grid-cols-4 md:gap-6">
            @for (i of [1, 2, 3, 4]; track i) { <div class="h-32 rounded-2xl bg-ink-200"></div> }
          </div>
          <div class="grid grid-cols-1 gap-6 lg:grid-cols-2">
            @for (i of [1, 2]; track i) { <div class="h-64 rounded-2xl bg-ink-200"></div> }
          </div>
        } @else {
          <div class="space-y-3">
            @for (i of [1, 2, 3, 4]; track i) { <div class="h-20 rounded-2xl bg-ink-200"></div> }
          </div>
        }
      </div>
    }
  `,
})
export class LoadingComponent {
  readonly kind = input<'rows' | 'cards' | 'inline'>('rows');
}

/** Nothing to show, after a successful answer. A next step can go inside the element. */
@Component({
  selector: 'app-empty',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  host: { class: 'block' },
  template: `
    <div class="text-center" [class]="inline() ? 'px-4 py-8' : 'rounded-2xl bg-white px-6 py-12 shadow-card'">
      <p [class]="inline() ? 'text-sm text-ink-500' : 'text-base font-medium text-ink-900'">{{ heading() }}</p>
      @if (text()) { <p class="mt-1 text-sm text-ink-500">{{ text() }}</p> }
      <ng-content />
    </div>
  `,
})
export class EmptyComponent {
  readonly heading = input.required<string>();
  readonly text = input('');
  readonly inline = input(false, { transform: booleanAttribute });
}

@Component({
  selector: 'app-load-error',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  host: { class: 'block' },
  template: `
    <div role="alert" class="notice-error flex flex-wrap items-center justify-center gap-3">
      {{ message }}
      <button type="button" (click)="retry.emit()" class="btn btn-secondary">Try again</button>
    </div>
  `,
})
export class LoadErrorComponent {
  @Input({ required: true }) message!: string;
  @Output() readonly retry = new EventEmitter<void>();
}
