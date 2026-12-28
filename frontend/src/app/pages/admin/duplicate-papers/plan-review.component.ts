import { Component, DestroyRef, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { ActivatedRoute, Router } from '@angular/router';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { Subject, catchError, firstValueFrom, map, of, switchMap } from 'rxjs';
import { DuplicatePapersApiService } from './duplicate-papers-api.service';
import { MergePlan } from './duplicate-papers.models';
import { classificationText, conflictText, riskText, survivorReasonText } from './duplicate-papers-text.util';
import { FriendlyApiError, friendlyApiError } from './duplicate-papers-error.util';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';

type PairRequest = { survivorId: number; loserId: number } | 'invalid';
type PlanLoadResult =
  | { kind: 'ok'; plan: MergePlan }
  | { kind: 'notFound' }
  | { kind: 'error' };

@Component({
  selector: 'app-plan-review',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, CommonModule],
  templateUrl: './plan-review.component.html',
})
export class PlanReviewComponent {
  private api = inject(DuplicatePapersApiService);
  private route = inject(ActivatedRoute);
  private router = inject(Router);
  private destroyRef = inject(DestroyRef);

  readonly classification = classificationText;
  readonly survivorReason = survivorReasonText;
  readonly conflict = conflictText;
  readonly risk = riskText;

  readonly plan = signal<MergePlan | null>(null);
  readonly loading = signal(true);
  readonly loadFailed = signal(false);
  readonly notFound = signal(false);
  readonly isSubmitting = signal(false);
  readonly submitError = signal<FriendlyApiError | null>(null);

  private survivorId = 0;
  private loserId = 0;

  // Fed both by real route-param changes (paramMap, below) and by the
  // Retry button, so a single switchMap pipeline gives both the same
  // guarantee: a newer request always cancels/supersedes an older one in
  // flight -- a stale response for an abandoned pair (or a stale retry)
  // can never land after a newer navigation has already replaced it.
  private readonly reload$ = new Subject<PairRequest>();

  constructor() {
    // Wire up the reload$ consumer BEFORE anything can push into it --
    // reload$ is a plain Subject, so a value pushed before this pipeline
    // subscribes is lost. The paramMap subscription below pushes
    // synchronously on its very first (current) value, so get this
    // ordering wrong and the initial load silently never happens.
    this.reload$.pipe(
      switchMap(req => {
        if (req === 'invalid') return of<PlanLoadResult>({ kind: 'notFound' });
        return this.api.plan(req.survivorId, req.loserId).pipe(
          map(plan => ({ kind: 'ok', plan }) as PlanLoadResult),
          catchError((err: any) => of<PlanLoadResult>(
            err?.status === 404 ? { kind: 'notFound' } : { kind: 'error' },
          )),
        );
      }),
      takeUntilDestroyed(this.destroyRef),
    ).subscribe(result => {
      this.loading.set(false);
      if (result.kind === 'ok') this.plan.set(result.plan);
      else if (result.kind === 'notFound') this.notFound.set(true);
      else this.loadFailed.set(true);
    });

    this.route.paramMap.subscribe(pm => {
      const survivorId = Number(pm.get('survivorId'));
      const loserId = Number(pm.get('loserId'));
      const valid = Number.isFinite(survivorId) && Number.isFinite(loserId)
        && survivorId > 0 && loserId > 0;

      // Clear the previous pair's plan the INSTANT the route changes,
      // before the new request even starts -- the old pair must never
      // linger on screen while the new one is still loading.
      this.plan.set(null);
      this.loadFailed.set(false);
      this.notFound.set(false);
      this.loading.set(true);

      if (!valid) {
        this.reload$.next('invalid');
        return;
      }
      this.survivorId = survivorId;
      this.loserId = loserId;
      this.reload$.next({ survivorId, loserId });
    });
  }

  retry(): void {
    if (this.loading()) return;
    this.loading.set(true);
    this.loadFailed.set(false);
    this.reload$.next({ survivorId: this.survivorId, loserId: this.loserId });
  }

  // The plan-review endpoint does not return a plan_id -- there is no
  // server-side "saved plan" concept for this interactive review flow
  // (that field exists only to label a MergeApproval row, see
  // merge_approval.py's create_pending_approval(); it is never validated
  // or interpreted server-side). This generates a free-text label from
  // the pair + timestamp purely for later identification in an approvals
  // list -- it carries no weight on the merge decision itself and is not
  // candidate/paper data.
  private generatePlanId(): string {
    return `interactive-${this.survivorId}-${this.loserId}-${Date.now()}`;
  }

  async requestApproval(): Promise<void> {
    const plan = this.plan();
    if (!plan || this.isSubmitting()) return; // guards against a double click submitting twice

    this.isSubmitting.set(true);
    this.submitError.set(null);
    try {
      const approval = await firstValueFrom(this.api.createApproval({
        survivor_id: plan.survivor,
        loser_id: plan.loser,
        plan_id: this.generatePlanId(),
        plan_fingerprint: plan.plan_fingerprint,
      }));
      this.router.navigate(['/admin/duplicate-papers/approvals', approval.approvalId]);
    } catch (err: any) {
      this.submitError.set(friendlyApiError(err));
    } finally {
      this.isSubmitting.set(false);
    }
  }

  // Convenience UX hint only -- NOT a security boundary. The backend
  // independently re-validates everything (tenant, conflicts, fingerprint)
  // before ever creating or executing anything; this purely saves the
  // reviewer a round trip when the plan itself already shows a blocker.
  get canRequestApproval(): boolean {
    const plan = this.plan();
    return !!plan && plan.unresolved_conflicts.length === 0;
  }
}
