import { Routes } from '@angular/router';
import { inject } from '@angular/core';
import { AuthService } from './core/services/auth.service';
import { adminGuard, authGuard, guestGuard, permissionGuard } from './core/guards/auth.guard';

// Every route below is lazy-loaded (loadComponent) so a first visit only
// pays for the page it actually lands on - not all ~25 pages plus their
// Chart.js/d3 dependencies bundled into the eagerly-loaded main chunk.
export const routes: Routes = [
  // Landing page for signed-out visitors. guestGuard bounces
  // already-authenticated users straight to /.
  {
    path: 'welcome',
    loadComponent: () =>
      import('./pages/welcome/welcome.component').then((m) => m.WelcomeComponent),
    canActivate: [guestGuard],
  },

  {
    path: 'login',
    title: 'Sign in',
    loadComponent: () =>
      import('./auth/login/login.component').then((m) => m.LoginComponent),
    canActivate: [guestGuard],
  },
  {
    path: 'register',
    title: 'Create account',
    loadComponent: () =>
      import('./auth/register/register.component').then((m) => m.RegisterComponent),
    canActivate: [guestGuard],
  },
  {
    path: 'forgot-password',
    title: 'Reset password',
    loadComponent: () =>
      import('./auth/forgot-password/forgot-password.component').then(
        (m) => m.ForgotPasswordComponent,
      ),
    canActivate: [guestGuard],
  },

  // Public dashboard - no login. Lazy standalone components deliberately
  // outside LayoutComponent so they skip the authenticated shell/sidebar.
  // Backed by the AllowAny /api/public/* endpoints.
  {
    path: 'public/:tenantSlug/dashboard',
    title: 'College dashboard',
    loadComponent: () =>
      import('./public/dashboard/public-dashboard.component')
        .then((m) => m.PublicDashboardComponent),
  },
  {
    path: 'public/:tenantSlug/researcher/:litrixId',
    title: 'Researcher',
    loadComponent: () =>
      import('./public/profile/public-profile.component')
        .then((m) => m.PublicProfileComponent),
  },

  {
    path: '',
    loadComponent: () =>
      import('./shared/layout/layout.component').then((m) => m.LayoutComponent),
    canActivate: [authGuard],
    children: [
      {
        path: '',
        title: 'Dashboard',
        loadComponent: () =>
          import('./pages/dashboard-router/dashboard-router.component')
            .then((m) => m.DashboardRouterComponent),
      },
      // Canonical profile URL, keyed on the public Lit-NNNNNN id.
      {
        path: 'profile/:litrixId',
        title: 'Researcher',
        loadComponent: () =>
          import('./components/researcher-profile/researcher-profile.component')
            .then((m) => m.ResearcherProfileComponent),
      },
      // Legacy alias so old links don't 404 - the component reads either param.
      {
        path: 'researcher/:id',
        title: 'Researcher',
        loadComponent: () =>
          import('./components/researcher-profile/researcher-profile.component')
            .then((m) => m.ResearcherProfileComponent),
      },
      {
        path: 'admin/registrations',
        title: 'Registrations',
        loadComponent: () =>
          import('./pages/admin/registrations/registrations.component')
            .then((m) => m.RegistrationsComponent),
        canActivate: [permissionGuard('approve_registrations')],
      },
      {
        path: 'admin/invitations',
        title: 'Invitations',
        loadComponent: () =>
          import('./pages/admin/invitations/invitations.component')
            .then((m) => m.InvitationsComponent),
        canActivate: [permissionGuard('manage_users')],
      },
      {
        path: 'admin/users',
        title: 'Users',
        loadComponent: () =>
          import('./pages/admin/users/users.component').then((m) => m.UsersComponent),
        canActivate: [permissionGuard('manage_users')],
      },
      {
        path: 'admin/audit',
        title: 'Audit log',
        loadComponent: () =>
          import('./pages/admin/audit/audit.component').then((m) => m.AuditComponent),
        canActivate: [permissionGuard('view_audit_log')],
      },
      // Duplicate-paper merge review (Phase 5E). Same permission that
      // gates the backend API (merge_approval.can_approve_merge() ==
      // manage_users or Admin) -- the frontend guard and backend
      // authorization agree by construction, not by coincidence; the
      // guard is a UX convenience only, never the real security boundary.
      {
        path: 'admin/duplicate-papers',
        title: 'Duplicate papers',
        loadComponent: () =>
          import('./pages/admin/duplicate-papers/candidates-list.component')
            .then((m) => m.CandidatesListComponent),
        canActivate: [permissionGuard('manage_users')],
      },
      {
        path: 'admin/duplicate-papers/plan/:survivorId/:loserId',
        title: 'Merge plan',
        loadComponent: () =>
          import('./pages/admin/duplicate-papers/plan-review.component')
            .then((m) => m.PlanReviewComponent),
        canActivate: [permissionGuard('manage_users')],
      },
      {
        path: 'admin/duplicate-papers/approvals',
        title: 'Merge approvals',
        loadComponent: () =>
          import('./pages/admin/duplicate-papers/approvals-list.component')
            .then((m) => m.ApprovalsListComponent),
        canActivate: [permissionGuard('manage_users')],
      },
      {
        path: 'admin/duplicate-papers/approvals/:approvalId',
        title: 'Merge approval',
        loadComponent: () =>
          import('./pages/admin/duplicate-papers/approval-detail.component')
            .then((m) => m.ApprovalDetailComponent),
        canActivate: [permissionGuard('manage_users')],
      },
      // Affiliation Review (Phase 3.5, Slice 1 -- REVIEWER_DIRECT only).
      // Same permission that gates the backend API
      // (review_affiliation, checked inside affiliation_review_service.py)
      // -- same "guard is a UX convenience only, never the real security
      // boundary" posture as the duplicate-papers routes above.
      {
        path: 'admin/affiliation-review',
        title: 'Affiliation review',
        loadComponent: () =>
          import('./pages/admin/affiliation-review/queue-list.component')
            .then((m) => m.QueueListComponent),
        canActivate: [permissionGuard('review_affiliation')],
      },
      // Author matches that need a person. The API allows user_type Admin only.
      {
        path: 'admin/author-reconciliation',
        title: 'Author reconciliation',
        loadComponent: () =>
          import('./admin/author-reconciliation/author-reconciliation.component')
            .then((m) => m.AuthorReconciliationComponent),
        canActivate: [adminGuard],
      },
      // Paper submissions by DOI (Phase 3.3). Same permission that gates
      // backend reviewer/decide access (approve_paper_submissions,
      // checked inline inside paper_submission_service.py) -- same "guard
      // is a UX convenience only, never the real security boundary"
      // posture as the affiliation-review/duplicate-papers routes above.
      {
        path: 'admin/paper-submissions',
        title: 'Paper submissions',
        loadComponent: () =>
          import('./pages/admin/paper-submissions/paper-submissions-queue.component')
            .then((m) => m.PaperSubmissionsQueueComponent),
        canActivate: [permissionGuard('approve_paper_submissions')],
      },
      {
        path: 'admin/paper-submissions/:submissionId',
        title: 'Paper submission',
        loadComponent: () =>
          import('./pages/admin/paper-submissions/paper-submission-detail.component')
            .then((m) => m.PaperSubmissionDetailComponent),
        canActivate: [permissionGuard('approve_paper_submissions')],
      },
      {
        path: 'admin/sync',
        title: 'Sync',
        loadComponent: () =>
          import('./pages/admin/sync/sync.component').then((m) => m.SyncComponent),
        canActivate: [permissionGuard('trigger_sync')],
      },
      {
        path: 'admin/wos-import',
        title: 'Web of Science import',
        loadComponent: () =>
          import('./pages/admin/wos-import/wos-import.component').then((m) => m.WosImportComponent),
        canActivate: [permissionGuard('trigger_sync')],
      },
      // Manual paper entry. Same permission that gates the backend API
      // (manual_paper_views._can_create_paper() == has_litrix_perm('trigger_sync'))
      // -- reused rather than inventing a new permission, since this is
      // the closest existing fit (every other "bring new paper data into
      // the system" action is already gated on it).
      {
        path: 'admin/papers/new',
        title: 'Add paper',
        loadComponent: () =>
          import('./pages/admin/manual-paper-entry/manual-paper-entry.component')
            .then((m) => m.ManualPaperEntryComponent),
        canActivate: [permissionGuard('trigger_sync')],
      },
      {
        path: 'admin/roles',
        title: 'Roles',
        loadComponent: () =>
          import('./pages/admin/roles/roles.component').then((m) => m.RolesComponent),
        canActivate: [permissionGuard('manage_roles')],
      },
      // Accreditation KPIs. A head of department gets only the own department
      // from the API.
      {
        path: 'admin/kpis',
        title: 'Accreditation KPIs',
        loadComponent: () =>
          import('./pages/admin/kpis/kpis.component').then((m) => m.KpisComponent),
        canActivate: [permissionGuard('view_all_researchers', 'view_dept_researchers')],
      },
      {
        // Visible to anyone who can manage campaigns or view reports.
        path: 'admin/research-reports',
        title: 'Research reports',
        loadComponent: () =>
          import('./pages/admin/campaigns/campaigns.component')
            .then((m) => m.CampaignsComponent),
        canActivate: [permissionGuard('manage_campaigns', 'view_campaign_reports')],
      },
      // Open to every authenticated user; the page shows an empty state
      // when there are no active campaigns, so authGuard alone is enough.
      {
        path: 'my-reports',
        title: 'My reports',
        loadComponent: () =>
          import('./pages/my-reports/my-reports.component').then((m) => m.MyReportsComponent),
      },
      {
        path: 'my-reports/:id',
        title: 'My report',
        loadComponent: () =>
          import('./pages/my-reports/my-report-detail.component')
            .then((m) => m.MyReportDetailComponent),
      },
      {
        path: 'departments',
        title: 'Departments',
        loadComponent: () =>
          import('./pages/departments/departments.component')
            .then((m) => m.DepartmentsComponent),
        canActivate: [permissionGuard(
          'view_all_researchers', 'view_dept_researchers', 'manage_departments',
        )],
      },
      // Collaboration graph, open to all authenticated users - centred
      // on whoever's viewing by default.
      {
        path: 'network',
        title: 'Research network',
        loadComponent: () =>
          import('./pages/network/network.component').then((m) => m.NetworkComponent),
      },

      // Chatbot surface. Lazy-loaded to keep the bundle lean; the RAG
      // backend lands later.
      {
        path: 'ai',
        title: 'Litrix AI',
        loadComponent: () =>
          import('./pages/ai/litrix-ai.component')
            .then(m => m.LitrixAiComponent),
      },
      {
        // Redirect to the signed-in user's own /profile/Lit-NNNNNN. A
        // function (not a string) so we can inject AuthService and read
        // litrix_id at navigation time; falls back to / if it's missing.
        path: 'me',
        redirectTo: () => {
          const auth = inject(AuthService);
          const lid = auth.user()?.litrix_id;
          return lid ? `/profile/${lid}` : '/';
        },
      },
      {
        path: 'settings',
        title: 'Settings',
        loadComponent: () =>
          import('./pages/settings/settings.component').then((m) => m.SettingsComponent),
      },
      {
        path: 'search',
        title: 'Search',
        loadComponent: () =>
          import('./pages/search/search.component').then((m) => m.SearchComponent),
      },
      {
        path: 'notifications',
        title: 'Notifications',
        loadComponent: () =>
          import('./pages/notifications/notifications.component')
            .then((m) => m.NotificationsComponent),
      },
    ],
  },

  { path: '**', redirectTo: '' },
];
