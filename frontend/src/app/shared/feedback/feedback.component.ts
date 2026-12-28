import {
  ChangeDetectionStrategy, Component, ElementRef, afterRenderEffect, inject, viewChild,
} from '@angular/core';
import { NavigationStart, Router } from '@angular/router';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { DialogService } from './dialog.service';
import { ToastService } from './toast.service';

/** Shows the toasts and the dialog of the whole app. Used once, in the root component. */
@Component({
  selector: 'app-feedback',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div class="fixed inset-x-4 bottom-4 z-[60] space-y-2 sm:left-auto sm:w-96">
      @for (t of toasts.toasts(); track t.id) {
        <div [attr.role]="t.kind === 'error' ? 'alert' : 'status'"
             class="flex items-start gap-3 rounded-xl border bg-white px-4 py-3 text-sm text-ink-900 shadow-hover"
             [class]="t.kind === 'error' ? 'border-red-300' : t.kind === 'success' ? 'border-green-300' : 'border-ink-300'">
          <span aria-hidden="true" class="mt-1.5 h-2 w-2 shrink-0 rounded-full"
                [class]="t.kind === 'error' ? 'bg-red-600' : t.kind === 'success' ? 'bg-green-600' : 'bg-accent'"></span>
          <p class="min-w-0 flex-1 whitespace-pre-line break-words" dir="auto">{{ t.text }}</p>
          <button type="button" aria-label="Dismiss" (click)="toasts.dismiss(t.id)"
                  class="-my-1.5 -mr-2 h-8 w-8 shrink-0 rounded-lg text-ink-500 hover:bg-ink-100">✕</button>
        </div>
      }
    </div>

    <!-- A native dialog keeps the focus inside, closes with Esc and gives the focus back. -->
    <dialog #box aria-labelledby="dialog-title" aria-describedby="dialog-text"
            (cancel)="$event.preventDefault(); dialog.answer(false)" (click)="onClick($event)"
            class="w-[calc(100%-2rem)] max-w-md rounded-2xl bg-white p-0 shadow-hover backdrop:bg-ink-900/40">
      @if (dialog.question(); as q) {
        <div class="p-6">
          <h2 id="dialog-title" class="text-lg font-semibold text-ink-900 break-words" dir="auto">{{ q.title }}</h2>
          <p id="dialog-text" class="mt-2 whitespace-pre-line break-words text-sm text-ink-600 empty:hidden">{{ q.text }}</p>
          <div class="mt-6 flex flex-wrap justify-end gap-2">
            <button type="button" data-answer="no" class="btn btn-secondary" (click)="dialog.answer(false)">Cancel</button>
            <button type="button" data-answer="yes" class="btn" (click)="dialog.answer(true)"
                    [class]="q.destructive ? 'btn-danger' : 'btn-primary'">{{ q.action }}</button>
          </div>
        </div>
      }
    </dialog>
  `,
})
export class FeedbackComponent {
  protected readonly toasts = inject(ToastService);
  protected readonly dialog = inject(DialogService);
  private readonly box = viewChild.required<ElementRef<HTMLDialogElement>>('box');

  constructor() {
    // After the render: the buttons must exist before one can have the focus.
    afterRenderEffect(() => {
      const question = this.dialog.question(), box = this.box().nativeElement;
      if (!question) {
        if (box.open) box.close();
        return;
      }
      if (!box.open) box.showModal();
      box.querySelector<HTMLElement>(question.destructive ? '[data-answer=no]' : '[data-answer=yes]')?.focus();
    });
    // The question belongs to the page that asked it.
    inject(Router).events.pipe(takeUntilDestroyed()).subscribe(e => {
      if (e instanceof NavigationStart && this.dialog.question()) this.dialog.answer(false);
    });
  }

  /** A click on the backdrop lands on the dialog element itself. */
  onClick(event: Event): void {
    if (event.target === this.box().nativeElement) this.dialog.answer(false);
  }
}
