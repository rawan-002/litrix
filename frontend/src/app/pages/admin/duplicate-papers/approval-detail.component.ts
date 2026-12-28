import { Component, DestroyRef, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { Subject, catchError, firstValueFrom, map, of, switchMap } from 'rxjs';
import { DuplicatePapersApiService } from './duplicate-papers-api.service';
import { ExecuteMergeResult, MergeApproval } from './duplicate-papers.models';
import { FriendlyApiError, friendlyApiError } from './duplicate-papers-error.util';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

type PendingAction = 'approve' | 'reject' | 'execute' | null;
type ApprovalLoadResult =
  | { kind: 'ok'; approval: MergeApproval }
  | { kind: 'notFound' }
  | { kind: 'error' };

@Component({
  selector: 'app-approval-detail',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, CommonModule, RouterLink],
  templateUrl: './approval-detail.component.html',
})
export class ApprovalDetailComponent {
  private api = inject(DuplicatePapersApiService);
  private route = inject(ActivatedRoute);
  private destroyRef = inject(DestroyRef);

  readonly approval = signal<MergeApproval | null>(null);
  readonly loading = signal(true);
  readonly loadFailed = signal(false);
  readonly notFound = signal(false);

  readonly pendingAction = signal<PendingAction>(null);
  readonly isSubmitting = signal(false);
  readonly actionError = signal<FriendlyApiError | null>(null);
  readonly rejectNotes = signal('');

  // Set only after a REAL `ok:true` response from the execute endpoint --
  // never set optimistically. See executeMerge() below.
  readonly executeResult = signal<ExecuteMergeResult | null>(null);

  private approvalId = 0;

  // Fed both by real route-param changes (paramMap, below) and the Retry
  // button -- same switchMap-cancellation reasoning as PlanReviewComponent:
  // a newer request always supersedes an older one still in flight.
  private readonly reload$ = new Subject<number | 'invalid'>();

  constructor() {
    // Wire up the reload$ consumer BEFORE anything can push into it -- see
    // the identical note in PlanReviewComponent's constructor: reload$ is
    // a plain Subject, and the paramMap subscription below pushes
    // synchronously on its very first (current) value.
    this.reload$.pipe(
      switchMap(req => {
        if (req === 'invalid') return of<ApprovalLoadResult>({ kind: 'notFound' });
        return this.api.approval(req).pipe(
          map(approval => ({ kind: 'ok', approval }) as ApprovalLoadResult),
          catchError((err: any) => of<ApprovalLoadResult>(
            err?.status === 404 ? { kind: 'notFound' } : { kind: 'error' },
          )),
        );
      }),
      takeUntilDestroyed(this.destroyRef),
    ).subscribe(result => {
      this.loading.set(false);
      if (result.kind === 'ok') this.approval.set(result.approval);
      else if (result.kind === 'notFound') this.notFound.set(true);
      else this.loadFailed.set(true);
    });

    this.route.paramMap.subscribe(pm => {
      const approvalId = Number(pm.get('approvalId'));
      const valid = Number.isFinite(approvalId) && approvalId > 0;

      // Clear the previous approval's data the INSTANT the route changes,
      // before the new request even starts.
      this.approval.set(null);
      this.loadFailed.set(false);
      this.notFound.set(false);
      this.pendingAction.set(null);
      this.executeResult.set(null);
      this.actionError.set(null);
      this.loading.set(true);

      if (!valid) {
        this.reload$.next('invalid');
        return;
      }
      this.approvalId = approvalId;
      this.reload$.next(approvalId);
    });
  }

  retry(): void {
    if (this.loading()) return;
    this.loading.set(true);
    this.loadFailed.set(false);
    this.reload$.next(this.approvalId);
  }

  openConfirm(action: PendingAction): void {
    this.actionError.set(null);
    this.pendingAction.set(action);
  }

  cancelConfirm(): void {
    this.pendingAction.set(null);
    this.rejectNotes.set('');
  }

  async confirmApprove(): Promise<void> {
    const a = this.approval();
    if (!a || this.isSubmitting()) return;
    this.isSubmitting.set(true);
    this.actionError.set(null);
    try {
      const updated = await firstValueFrom(
        this.api.approve(a.approvalId, { expected_plan_fingerprint: a.planFingerprint }),
      );
      this.approval.set(updated);
      this.pendingAction.set(null);
    } catch (err: any) {
      this.actionError.set(friendlyApiError(err));
    } finally {
      this.isSubmitting.set(false);
    }
  }

  async confirmReject(): Promise<void> {
    const a = this.approval();
    if (!a || this.isSubmitting()) return;
    this.isSubmitting.set(true);
    this.actionError.set(null);
    try {
      const updated = await firstValueFrom(
        this.api.reject(a.approvalId, {
          expected_plan_fingerprint: a.planFingerprint,
          notes: this.rejectNotes() || undefined,
        }),
      );
      this.approval.set(updated);
      this.pendingAction.set(null);
      this.rejectNotes.set('');
    } catch (err: any) {
      this.actionError.set(friendlyApiError(err));
    } finally {
      this.isSubmitting.set(false);
    }
  }

  // Guarded by isSubmitting() the same way as confirmApprove/confirmReject
  // above -- a second click while the first execute call is still in
  // flight is a no-op, preventing a duplicate execution attempt from ever
  // being sent. Success is reported ONLY from the real `ok:true` response
  // the service resolves (never assumed); a backend-level block
  // (`ok:false`, folded back into a normal emission by the service, see
  // duplicate-papers-api.service.ts) is rendered as an explicit failure,
  // never silently treated as success.
  async confirmExecute(): Promise<void> {
    const a = this.approval();
    if (!a || this.isSubmitting()) return;
    this.isSubmitting.set(true);
    this.actionError.set(null);
    try {
      const result = await firstValueFrom(
        this.api.execute(a.approvalId, { expected_plan_fingerprint: a.planFingerprint }),
      );
      this.executeResult.set(result);
      if (result.ok) {
        // Refresh from the backend rather than assuming the shape of the
        // post-execute approval row.
        const refreshed = await firstValueFrom(this.api.approval(a.approvalId));
        this.approval.set(refreshed);
      }
      this.pendingAction.set(null);
    } catch (err: any) {
      // A genuine HTTP/permission/network error, not a business-rule block
      // (those come back as a normal `ok:false` emission, handled above).
      this.actionError.set(friendlyApiError(err));
    } finally {
      this.isSubmitting.set(false);
    }
  }

  canApproveOrReject(a: MergeApproval): boolean {
    return a.status === 'PENDING';
  }

  // No "canRevoke" -- revocation is deliberately NOT implemented in this
  // phase. merge_approval.py::revoke_approved() exists in the protected
  // backend, but Phase 5D never exposed an HTTP endpoint for it, so there
  // is nothing real for a revoke button to call. See the implementation
  // report's "Remaining gaps" section.
  canExecute(a: MergeApproval): boolean {
    return a.status === 'APPROVED';
  }

  // Angular template expressions can't do a TypeScript `as any` cast to
  // narrow a discriminated union -- these two small getters do the
  // narrowing in code instead, so the template can stay a plain `{{ }}`
  // interpolation with no unsafe cast.
  get executeBlockedReason(): string | null {
    const r = this.executeResult();
    return r && !r.ok ? r.blockedReason : null;
  }

  get executeAuditLogId(): number | null {
    const r = this.executeResult();
    return r && r.ok ? r.auditLogId : null;
  }
}
