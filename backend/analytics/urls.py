"""
Analytics URL routing.

Pattern: DRF's DefaultRouter auto-generates list+detail URLs for each
ViewSet. The result:

    /api/researchers/
    /api/researchers/{user_id}/
    /api/researchers/{user_id}/papers/   ← from @action

    /api/departments/
    /api/departments/{id}/
    /api/departments/{id}/researchers/   ← from @action

    /api/papers/top/
    /api/papers/top/{paper_id}/

    /api/trends/

    /api/stats/overview/                 ← function view

The auto-generated browsable API at /api/ shows the full route map.
"""
from django.urls import path, include
from rest_framework.routers import DefaultRouter

from .views import (
    ResearcherViewSet, DepartmentViewSet,
    TopPaperViewSet, PublicationTrendViewSet,
    overview, classified_papers, yearly_breakdown, export_excel,
    export_my_papers, paper_detail, universal_search,
)
from . import (
    campaign_views, my_reports_views, reconciliation_views,
    network_views, public_views, ai_views, duplicate_merge_views, kpi_views,
    wos_import_views,
)

router = DefaultRouter()
router.register(r'researchers',  ResearcherViewSet,       basename='researcher')
router.register(r'departments',  DepartmentViewSet,       basename='department')
router.register(r'papers/top',   TopPaperViewSet,         basename='top-paper')
router.register(r'trends',       PublicationTrendViewSet, basename='trend')

urlpatterns = [
    path('', include(router.urls)),
    path('stats/overview/',     overview,           name='overview'),
    path('stats/classified-papers/', classified_papers, name='classified-papers'),
    path('yearly-breakdown/',   yearly_breakdown,   name='yearly-breakdown'),
    path('export/excel/',       export_excel,       name='export-excel'),
    path('export/my-papers/',   export_my_papers,   name='export-my-papers'),
    path('papers/<int:paper_id>/detail/', paper_detail, name='paper-detail'),
    path('search/',             universal_search,   name='universal-search'),

    path('ai/chat/',            ai_views.chat,      name='ai-chat'),

    # ---- Reporting Campaigns (admin) ----
    path('campaigns/',
         campaign_views.campaign_list_create,
         name='campaign-list-create'),
    path('campaigns/<int:campaign_id>/',
         campaign_views.campaign_detail,
         name='campaign-detail'),
    path('campaigns/<int:campaign_id>/open/',
         campaign_views.campaign_open,
         name='campaign-open'),
    path('campaigns/<int:campaign_id>/close/',
         campaign_views.campaign_close,
         name='campaign-close'),
    path('campaigns/<int:campaign_id>/submissions/',
         campaign_views.campaign_submissions,
         name='campaign-submissions'),
    path('campaigns/<int:campaign_id>/submissions/<int:submission_id>/',
         campaign_views.campaign_submission_detail,
         name='campaign-submission-detail'),
    path('campaigns/<int:campaign_id>/export/',
         campaign_views.campaign_export,
         name='campaign-export'),

    # ---- My Reports (researcher) ----
    path('my-reports/',
         my_reports_views.my_submissions,
         name='my-submissions'),
    path('my-reports/<int:submission_id>/',
         my_reports_views.submission_detail,
         name='submission-detail'),
    path('my-reports/<int:submission_id>/decisions/',
         my_reports_views.record_decision,
         name='submission-record-decision'),
    path('my-reports/<int:submission_id>/missing/',
         my_reports_views.add_missing,
         name='submission-add-missing'),
    path('my-reports/<int:submission_id>/decisions/<int:decision_id>/',
         my_reports_views.delete_decision,
         name='submission-delete-decision'),
    path('my-reports/<int:submission_id>/submit/',
         my_reports_views.submit_submission,
         name='submission-submit'),

    # ---- Research Network (collaboration graph) ----
    path('researchers/<str:pk>/network/',
         network_views.researcher_network,
         name='researcher-network'),
    # ---- Researcher-editable interests (Scholar-style labels) ----
    path('researchers/<str:pk>/interests/',
         network_views.researcher_interests,
         name='researcher-interests'),

    # ---- Author Reconciliation (admin) ----
    path('admin/author-review-queue/',
         reconciliation_views.review_queue_list,
         name='author-review-queue-list'),
    path('admin/author-review-queue/stats/',
         reconciliation_views.review_queue_stats,
         name='author-review-queue-stats'),
    path('admin/author-review-queue/unlinked/<int:author_link_id>/confirm/',
         reconciliation_views.review_unlinked_confirm,
         name='author-review-unlinked-confirm'),
    path('admin/author-review-queue/<int:review_id>/decide/',
         reconciliation_views.review_queue_decide,
         name='author-review-queue-decide'),

    # ---- Duplicate-Paper Merge Review (Phase 5D) ----
    path('duplicates/candidates/',
         duplicate_merge_views.list_candidates,
         name='duplicates-candidates'),
    path('duplicates/pairs/<int:paper_a>/<int:paper_b>/plan/',
         duplicate_merge_views.get_merge_plan,
         name='duplicates-plan'),
    path('duplicates/approvals/',
         duplicate_merge_views.approvals_list_create,
         name='duplicates-approvals-list-create'),
    path('duplicates/approvals/<int:approval_id>/',
         duplicate_merge_views.get_approval,
         name='duplicates-approval-detail'),
    path('duplicates/approvals/<int:approval_id>/approve/',
         duplicate_merge_views.approve_approval,
         name='duplicates-approval-approve'),
    path('duplicates/approvals/<int:approval_id>/reject/',
         duplicate_merge_views.reject_approval,
         name='duplicates-approval-reject'),
    path('duplicates/approvals/<int:approval_id>/execute/',
         duplicate_merge_views.execute_merge,
         name='duplicates-approval-execute'),

    # ---- Accreditation KPIs (read-only, view_all/view_dept_researchers) ----
    path('accreditation-kpis/', kpi_views.summary, name='accreditation-kpis'),
    path('accreditation-kpis/list/', kpi_views.evidence, name='accreditation-kpis-list'),
    path('accreditation-kpis/export/', kpi_views.export_excel, name='accreditation-kpis-export'),

    # ---- Web of Science import (trigger_sync) ----
    path('wos-import/', wos_import_views.overview, name='wos-import'),
    path('wos-import/preview/', wos_import_views.preview, name='wos-import-preview'),
    path('wos-import/export/', wos_import_views.export_excel, name='wos-import-export'),
    path('wos-import/import/', wos_import_views.run, name='wos-import-run'),

    # ---- PUBLIC DASHBOARD (no auth, read-only for supervisor) ----
    # See public_views.py for the security stance + endpoint contract.
    # <str:tenant_slug> resolves to a real, active Tenant row inside each
    # view (_resolve_tenant_or_404) -- a missing/unknown/inactive slug 404s,
    # there is no default tenant and no un-scoped fallback path.
    path('public/<str:tenant_slug>/overview/',
         public_views.overview,
         name='public-overview'),
    path('public/<str:tenant_slug>/departments/',
         public_views.departments_list,
         name='public-departments'),
    path('public/<str:tenant_slug>/researchers/',
         public_views.researchers_list,
         name='public-researchers'),
    path('public/<str:tenant_slug>/researchers/<str:litrix_id>/profile/',
         public_views.researcher_profile,
         name='public-researcher-profile'),
    path('public/<str:tenant_slug>/papers/',
         public_views.papers_list,
         name='public-papers'),
    path('public/<str:tenant_slug>/trends/',
         public_views.trends,
         name='public-trends'),
    path('public/<str:tenant_slug>/kpis/',
         public_views.kpis,
         name='public-kpis'),
    path('public/<str:tenant_slug>/papers/<int:paper_id>/detail/',
         public_views.paper_detail,
         name='public-paper-detail'),
    path('public/<str:tenant_slug>/export/excel/',
         public_views.export_excel,
         name='public-export-excel'),
]
