from django.urls import path

from . import paper_metadata_views as views

urlpatterns = [
    path('jobs/', views.create_job, name='paper-metadata-create-job'),
    path('jobs/<int:job_id>/', views.get_job, name='paper-metadata-get-job'),
]
