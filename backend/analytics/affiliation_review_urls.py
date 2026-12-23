from django.urls import path

from . import affiliation_review_views as views

urlpatterns = [
    path('papers/', views.null_affiliation_papers, name='affiliation-review-papers'),
    path('papers/<int:paper_id>/wos-evidence/', views.wos_evidence, name='affiliation-review-wos-evidence'),
    path('papers/<int:paper_id>/decide/', views.decide_reviewer_direct, name='affiliation-review-decide'),
]
