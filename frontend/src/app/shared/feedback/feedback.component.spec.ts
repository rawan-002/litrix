import { ComponentFixture, TestBed } from '@angular/core/testing';
import { NavigationStart, Router } from '@angular/router';
import { Subject } from 'rxjs';
import { DialogService } from './dialog.service';
import { FeedbackComponent } from './feedback.component';
import { ToastService } from './toast.service';

// jsdom has no modal dialogs.
const proto = HTMLDialogElement.prototype;
const original = { showModal: proto.showModal, close: proto.close };

describe('FeedbackComponent', () => {
  let fixture: ComponentFixture<FeedbackComponent>;
  const events = new Subject<unknown>();
  const root = () => fixture.nativeElement as HTMLElement;
  const box = () => root().querySelector('dialog')!;
  const button = (answer: 'yes' | 'no') => root().querySelector<HTMLButtonElement>(`[data-answer=${answer}]`)!;

  beforeEach(() => {
    proto.showModal = function () { this.setAttribute('open', ''); };
    proto.close = function () { this.removeAttribute('open'); };
    TestBed.configureTestingModule({
      imports: [FeedbackComponent], providers: [{ provide: Router, useValue: { events } }],
    });
    fixture = TestBed.createComponent(FeedbackComponent);
    document.body.appendChild(fixture.nativeElement);   // only an attached element can have the focus
    fixture.detectChanges();
  });

  afterEach(() => {
    fixture.nativeElement.remove();
    Object.assign(proto, original);
    vi.useRealTimers();
  });

  function ask(destructive: boolean) {
    const answer = TestBed.inject(DialogService).confirm({
      title: 'Delete the role "Editor"?', text: 'It cannot be undone.', action: 'Delete', destructive,
    });
    fixture.detectChanges();
    return answer;
  }

  it('names the item and the action, and focuses Cancel when the action is destructive', () => {
    ask(true);
    expect(box().open).toBe(true);
    expect(box().textContent).toContain('Delete the role "Editor"?');
    expect(box().textContent).toContain('It cannot be undone.');
    expect(button('yes').textContent).toContain('Delete');
    expect(button('yes').className).toContain('btn-danger');
    expect(document.activeElement).toBe(button('no'));
  });

  it('focuses the action when it is not destructive', () => {
    ask(false);
    expect(document.activeElement).toBe(button('yes'));
    expect(button('yes').className).toContain('btn-primary');
  });

  it('says yes only for the button of the action, and closes', async () => {
    let answer = ask(true);
    button('yes').click();
    fixture.detectChanges();
    expect(await answer).toBe(true);
    expect(box().open).toBe(false);

    answer = ask(true);
    button('no').click();
    expect(await answer).toBe(false);
  });

  it('says no for Esc, for a click beside the dialog and when the page changes', async () => {
    for (const leave of [
      () => box().dispatchEvent(new Event('cancel', { cancelable: true })),   // what Esc fires
      () => box().click(),
      () => events.next(new NavigationStart(1, '/')),
    ]) {
      const answer = ask(true);
      leave();
      fixture.detectChanges();
      expect(await answer).toBe(false);
      expect(box().open).toBe(false);
    }
  });

  it('does not close for a click inside the dialog', () => {
    ask(true);
    root().querySelector<HTMLElement>('#dialog-title')!.click();
    fixture.detectChanges();
    expect(box().open).toBe(true);
  });

  it('counts an open question as cancelled when another one is asked', async () => {
    const first = ask(true);
    const second = ask(false);
    expect(await first).toBe(false);
    button('yes').click();
    expect(await second).toBe(true);
  });

  it('takes a success away by itself, and keeps an error until it is dismissed', () => {
    vi.useFakeTimers();
    const toast = TestBed.inject(ToastService);
    toast.success('Link copied to clipboard');
    toast.error('Failed to delete user');
    toast.error('Failed to delete user');               // the same message once
    fixture.detectChanges();
    expect(root().querySelectorAll('[role=status]').length).toBe(1);
    expect(root().querySelectorAll('[role=alert]').length).toBe(1);

    vi.advanceTimersByTime(60_000);
    fixture.detectChanges();
    expect(root().textContent).not.toContain('Link copied');
    expect(root().textContent).toContain('Failed to delete user');

    root().querySelector<HTMLButtonElement>('[aria-label=Dismiss]')!.click();
    fixture.detectChanges();
    expect(root().textContent).not.toContain('Failed to delete user');
  });
});
