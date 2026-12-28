import { Injectable, signal } from '@angular/core';

export interface DialogQuestion {
  /** The action with the person or the item: 'Delete the role "Editor"?' */
  title: string;
  /** What happens next. */
  text?: string;
  /** The label of the button that goes on, such as "Delete". */
  action: string;
  /** Red button, and Cancel has the focus. */
  destructive?: boolean;
}

/** Asks before an action: `if (!(await dialog.confirm({...}))) return;` */
@Injectable({ providedIn: 'root' })
export class DialogService {
  readonly question = signal<DialogQuestion | null>(null);
  private answered: (yes: boolean) => void = () => {};

  confirm(question: DialogQuestion): Promise<boolean> {
    this.answer(false);   // a question that is still open counts as cancelled
    this.question.set(question);
    return new Promise(resolve => (this.answered = resolve));
  }

  answer(yes: boolean): void {
    this.question.set(null);
    this.answered(yes);
    this.answered = () => {};
  }
}
