"""
Litrix Backend URL routing.

Top-level routes:
    /admin/               → Django admin (for emergency DB inspection)
    /api/                 → DRF endpoints (analytics app)
    /api/manual-papers/   → manual paper-entry API (kept out of
                            analytics.urls, which is a protected,
                            already-committed file for the duplicate-
                            merge feature)
    /api/paper-metadata/  → DOI metadata job API (Phase 2 of DOI-based
                            research submission; same reason as
                            manual-papers above -- kept out of the
                            protected analytics.urls)
    /api/paper-submissions/ → Paper submission & approval workflow
                            (Phase 3 of DOI-based research submission;
                            same reason as manual-papers/paper-metadata
                            above -- kept out of the protected analytics.urls)
    /api/affiliation-review/ → Affiliation Attestation & Reviewer Queue
                            (Phase 3.5; same reason as manual-papers/
                            paper-metadata/paper-submissions above -- kept
                            out of the protected analytics.urls)
    /api-auth/            → DRF browsable login/logout (dev only)
"""
from django.contrib import admin
from django.urls import path, include

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/auth/', include('accounts.urls')),
    path('api/manual-papers/', include('analytics.manual_paper_urls')),
    path('api/paper-metadata/', include('analytics.paper_metadata_urls')),
    path('api/paper-submissions/', include('analytics.paper_submission_urls')),
    path('api/affiliation-review/', include('analytics.affiliation_review_urls')),
    path('api/', include('analytics.urls')),
    path('api-auth/', include('rest_framework.urls')),
]
