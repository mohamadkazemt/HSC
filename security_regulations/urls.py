from django.urls import path

from . import views

app_name = 'security_regulations'

urlpatterns = [
    path('', views.regulation_list, name='list'),
    path('report/', views.hr_report, name='hr_report'),
    path('report/export/', views.hr_report_export, name='hr_report_export'),
    path('attempt/<int:attempt_id>/', views.exam_result, name='exam_result'),
    path('certificate/<slug:slug>/<int:user_id>/', views.certificate_view, name='certificate'),
    path('<slug:slug>/', views.regulation_detail, name='detail'),
    path('<slug:slug>/acknowledge/', views.regulation_acknowledge, name='acknowledge'),
    path('<slug:slug>/exam/', views.regulation_exam, name='exam'),
]
