import { Injectable, signal } from '@angular/core';

export type ToastKind = 'success' | 'info' | 'error';
export interface Toast { id: number; kind: ToastKind; text: string; }

const SUCCESS_MS = 5000;

/** Short messages in a corner of the page. Only a success goes away by itself. */
@Injectable({ providedIn: 'root' })
export class ToastService {
  readonly toasts = signal<Toast[]>([]);
  private lastId = 0;

  success(text: string): void { this.add('success', text); }
  info(text: string): void { this.add('info', text); }
  error(text: string): void { this.add('error', text); }

  dismiss(id: number): void {
    this.toasts.update(list => list.filter(t => t.id !== id));
  }

  private add(kind: ToastKind, text: string): void {
    const id = ++this.lastId;
    // The same message twice is one message.
    this.toasts.update(list => [...list.filter(t => t.text !== text), { id, kind, text }]);
    if (kind === 'success') setTimeout(() => this.dismiss(id), SUCCESS_MS);
  }
}
