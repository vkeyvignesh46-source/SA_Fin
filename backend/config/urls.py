from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from core.views import (
    AdminUserViewSet,
    CustomerViewSet,
    DashboardView,
    LoanViewSet,
    PaymentTransactionViewSet,
    PaymentViewSet,
    SiteContentViewSet,
)

router = DefaultRouter()
router.register('customers', CustomerViewSet, basename='customer')
router.register('loans', LoanViewSet, basename='loan')
router.register('payments', PaymentViewSet, basename='payment')
router.register('transactions', PaymentTransactionViewSet, basename='transaction')
router.register('site-content', SiteContentViewSet, basename='site-content')
router.register('admins', AdminUserViewSet, basename='admins')

urlpatterns = [
    path('django-admin/', admin.site.urls),
    path('api/auth/token/', TokenObtainPairView.as_view()),
    path('api/auth/refresh/', TokenRefreshView.as_view()),
    path('api/dashboard/', DashboardView.as_view()),
    path('api/', include(router.urls)),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
