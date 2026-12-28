import {
  ChangeDetectionStrategy, Component, EventEmitter, Input, OnDestroy, Output, signal,
} from '@angular/core';

const SLOW_AFTER_MS = 5000;

/** Put it beside the skeleton of a page. The free server sleeps, and the first
 *  answer can take a minute, so this explains a long wait. */
@Component({
  selector: 'app-server-wait',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <p role="status" class="text-sm text-gray-500 text-center" [class.sr-only]="!slow()">
      {{ slow() ? 'Starting the server, this can take up to a minute' : 'Loading' }}
    </p>
  `,
})
export class ServerWaitComponent implements OnDestroy {
  readonly slow = signal(false);
  private readonly timer = setTimeout(() => this.slow.set(true), SLOW_AFTER_MS);

  ngOnDestroy(): void {
    clearTimeout(this.timer);
  }
}

@Component({
  selector: 'app-load-error',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div role="alert" class="flex flex-wrap items-center justify-center gap-3 rounded-xl border border-red-200
                             bg-red-50 px-4 py-3 text-sm text-red-800">
      {{ message }}
      <button type="button" (click)="retry.emit()" class="font-medium underline">Try again</button>
    </div>
  `,
})
export class LoadErrorComponent {
  @Input({ required: true }) message!: string;
  @Output() readonly retry = new EventEmitter<void>();
}
