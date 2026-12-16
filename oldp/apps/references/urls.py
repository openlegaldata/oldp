from django.urls import path

from . import views

app_name = "references"
urlpatterns = [
    path("<int:pk>/info/", views.citation_info_view, name="info"),
    path("<int:pk>/suggest/", views.suggest_view, name="suggest"),
]
