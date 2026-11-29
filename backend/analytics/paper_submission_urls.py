from django.urls import path

from . import paper_submission_views as views

urlpatterns = [
    # Must come before '<int:submission_id>/' -- Django resolves path()
    # patterns in order, and 'check-doi' would otherwise never match
    # <int:submission_id>'s converter (it only accepts digits, so this is
    # not actually ambiguous -- listed first anyway for readability).
    path('check-doi/', views.check_doi, name='paper-submission-check-doi'),
    path('', views.submissions_list_create, name='paper-submission-list-create'),
    path('<int:submission_id>/', views.get_submission, name='paper-submission-detail'),
    path('<int:submission_id>/approve/', views.approve_submission, name='paper-submission-approve'),
    path('<int:submission_id>/reject/', views.reject_submission, name='paper-submission-reject'),
]
