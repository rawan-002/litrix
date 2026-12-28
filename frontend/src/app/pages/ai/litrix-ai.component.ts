import {
  Component, signal, computed, inject, ElementRef, viewChild, effect,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { AiService, ChatTurn } from './ai.service';
import { PageHeaderComponent } from '../../shared/page-header/page-header.component';

@Component({
  selector: 'app-litrix-ai',
  standalone: true,
  imports: [PageHeaderComponent, CommonModule, FormsModule],
  template: `
    <div class="flex flex-col page-narrow h-[calc(100vh-7rem)]">
      <app-page-header class="border-b border-ink-200" heading="Litrix AI" help="Smart research assistant" />

      <div #scroll class="flex-1 overflow-y-auto py-6 space-y-5">
        @for (m of messages(); track $index) {
          <div class="flex" [class.justify-end]="m.role === 'user'">
            <div class="max-w-[80%] px-4 py-2.5 rounded-2xl text-sm leading-relaxed
                        whitespace-pre-wrap"
                 [class]="m.role === 'user'
                   ? 'bg-ink-900 text-white rounded-br-md'
                   : 'bg-ink-50 text-ink-800 rounded-bl-md'">
              {{ m.text }}
            </div>
          </div>
        }
        @if (thinking()) {
          <div class="flex">
            <div class="px-4 py-2.5 rounded-2xl rounded-bl-md bg-ink-50 text-ink-500 text-sm">
              …
            </div>
          </div>
        }
        @if (error()) {
          <div class="flex">
            <div role="alert" class="notice-error">
              {{ error() }}
            </div>
          </div>
        }

        @if (showSuggestions()) {
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-2 pt-1">
            @for (q of suggestedQuestions; track q) {
              <button (click)="askSuggested(q)"
                      class="text-start px-4 py-3 rounded-xl border border-ink-100
                             bg-white hover:border-accent hover:bg-accent-light
                             transition-colors text-sm text-ink-700">
                {{ q }}
              </button>
            }
          </div>
        }
      </div>

      <div class="pt-3 border-t border-ink-100">
        <div class="flex items-end gap-2 bg-ink-50 rounded-2xl px-3 py-2
                    focus-within:ring-2 focus-within:ring-accent/20">
          <textarea
            [(ngModel)]="draft"
            (keydown.enter)="onEnter($event)"
            rows="1"
            placeholder="Type your question…"
            class="flex-1 bg-transparent resize-none outline-none text-sm
                   text-ink-800 placeholder:text-ink-500 max-h-32 py-1.5"></textarea>
          <button
            (click)="send()"
            [disabled]="!canSend()"
            aria-label="Send" class="btn btn-primary shrink-0 w-10 px-0">
            ↑
          </button>
        </div>
        <p class="text-xs text-ink-500 text-center mt-2">
          Litrix AI is under development.
        </p>
      </div>
    </div>
  `,
})
export class LitrixAiComponent {
  private ai = inject(AiService);
  private scrollEl = viewChild<ElementRef<HTMLDivElement>>('scroll');

  readonly messages = signal<ChatTurn[]>([
    {
      role: 'assistant',
      text: 'Hi, I\'m Litrix AI. Ask me about papers, researchers, and stats across the platform.',
    },
  ]);
  readonly thinking = signal(false);
  readonly error = signal<string | null>(null);
  draft = '';

  readonly canSend = computed(() => this.draft.trim().length > 0 && !this.thinking());

  // Quick-start prompts covering the platform's actual data surfaces (KPIs,
  // Q1-4, departments, top researchers, trends, venue types) - shown only
  // before the first real question so a blank chat doesn't feel like a dead
  // end. Hidden once the conversation has started to avoid clutter.
  readonly suggestedQuestions = [
    'How many papers were published this year?',
    'Who are the top-cited researchers in Computer Science?',
    'Show me all Q1 journal papers',
    "What's the publication trend over the last 5 years?",
    'Which department has the most Q1 papers?',
    'How many books and book chapters do we have?',
  ];
  readonly showSuggestions = computed(() =>
    !this.messages().some(m => m.role === 'user'),
  );

  constructor() {
    effect(() => {
      this.messages();
      this.thinking();
      queueMicrotask(() => {
        const el = this.scrollEl()?.nativeElement;
        if (el) el.scrollTop = el.scrollHeight;
      });
    });
  }

  askSuggested(question: string) {
    if (this.thinking()) return;
    this.draft = question;
    this.send();
  }

  onEnter(ev: Event) {
    const ke = ev as KeyboardEvent;
    if (!ke.shiftKey) {
      ev.preventDefault();
      this.send();
    }
  }

  send() {
    const text = this.draft.trim();
    if (!text || this.thinking()) return;

    const history = this.messages();
    this.messages.update(m => [...m, { role: 'user', text }]);
    this.draft = '';
    this.error.set(null);
    this.thinking.set(true);

    this.ai.ask(text, history).subscribe({
      next: res => {
        this.thinking.set(false);
        this.messages.update(m => [...m, { role: 'assistant', text: res.reply }]);
      },
      error: err => {
        this.thinking.set(false);
        this.error.set(err?.error?.error || 'Something went wrong. Please try again.');
      },
    });
  }
}
