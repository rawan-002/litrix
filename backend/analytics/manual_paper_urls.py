"""
URL routing for the manual paper-entry API. Kept in its own module,
included from the ROOT urls.py (backend/litrix_backend/urls.py) rather
than from backend/analytics/urls.py -- analytics/urls.py is one of the
nine files committed as part of the duplicate-merge feature and is out
of scope for this task; adding routes here avoids touching it.
"""
from django.urls import path

from . import manual_paper_views as views

urlpatterns = [
    path('check-duplicates/', views.check_duplicates, name='manual-paper-check-duplicates'),
    path('issue-year/', views.issue_year, name='manual-paper-issue-year'),
    path('', views.create_paper, name='manual-paper-create'),
]
