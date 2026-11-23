from django.urls import path

from . import paper_submission_views as views

urlpatterns = [
    path('', views.submissions_list_create, name='paper-submission-list-create'),
    path('<int:submission_id>/', views.get_submission, name='paper-submission-detail'),
    path('<int:submission_id>/approve/', views.approve_submission, name='paper-submission-approve'),
    path('<int:submission_id>/reject/', views.reject_submission, name='paper-submission-reject'),
]
