"""
Phase 3.2, Slice 1 -- TEST-ONLY Django settings for running against
::1:5433/litrix_mt_test ONLY. Never imports litrix_backend.settings (that
module calls load_dotenv() at line 16, unconditionally, the moment it is
imported -- confirmed by direct read this phase) and never reads .env
itself. This module is not referenced by any other settings module, by
manage.py, by run_migration.py, or by any production/deploy path.

Hard guard: refuses to import at all unless DATABASES['default'] points
at exactly the confirmed local test target, with no PASSWORD key (pgpass
only, exactly like every other Phase 3.1/3.2 script).
"""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = True
SECRET_KEY = 'phase-3-2-slice-1-test-only-not-a-real-secret'
ALLOWED_HOSTS = ['*']

# Minimum app set actually needed: AUTH_USER_MODEL = 'accounts.User' needs
# the auth + contenttypes apps loaded for Django's app registry to resolve
# it; rest_framework is needed because manual_paper_views.py uses
# @api_view/@permission_classes; accounts/analytics are the two apps whose
# code this test actually exercises. Deliberately omitting
# django.contrib.admin/staticfiles/sessions/messages/corsheaders/
# django_filters/simplejwt -- none of them are reached by calling
# create_paper() directly with a manually-built request + user.
INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'rest_framework',
    'accounts',
    'analytics',
]

AUTH_USER_MODEL = 'accounts.User'

MIDDLEWARE = []  # not needed -- views are called directly, not through the full WSGI stack

ROOT_URLCONF = 'litrix_backend.urls'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

USE_TZ = True  # the schema's TIMESTAMPTZ columns need timezone-aware datetimes
TIME_ZONE = 'UTC'

class PassthroughAuthentication:
    """Test-only DRF authenticator: trusts whatever the test harness already
    set on the underlying Django HttpRequest's .user attribute, instead of
    re-deriving it from a session/JWT (which this harness has none of).
    DRF's own Request.user property ignores a manually-set req.user unless
    some authenticator explicitly returns it -- this is that authenticator."""
    def authenticate(self, request):
        user = getattr(request._request, 'user', None)
        if user is None:
            return None
        return (user, None)

    def authenticate_header(self, request):
        return 'Bearer'     # an anonymous request gets 401, as with the real JWT class


REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'litrix_backend.settings_local_test.PassthroughAuthentication',
    ],
}

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'HOST': '::1',
        'PORT': 5433,
        'NAME': 'litrix_mt_test',
        'USER': 'postgres',
        # Deliberately NO 'PASSWORD' key -- psycopg2 (which Django's
        # postgresql backend uses) falls back to the standard Windows
        # pgpass file automatically when none is supplied, exactly as
        # every Phase 3.1 script already relied on.
    }
}

# --- Hard guard: refuse to run against anything else. ---
# `assert` is disabled under `python -O`, so an actual exception is raised
# instead -- this guard must not depend on assertions being enabled.
from django.core.exceptions import ImproperlyConfigured

_db = DATABASES['default']
if _db['HOST'] != '::1':
    raise ImproperlyConfigured(f"refusing to run: HOST is {_db['HOST']!r}, not '::1'")
if _db['PORT'] != 5433:
    raise ImproperlyConfigured(f"refusing to run: PORT is {_db['PORT']!r}, not 5433")
if _db['NAME'] != 'litrix_mt_test':
    raise ImproperlyConfigured(f"refusing to run: NAME is {_db['NAME']!r}, not 'litrix_mt_test'")
if 'PASSWORD' in _db:
    raise ImproperlyConfigured("refusing to run: a PASSWORD key was found -- pgpass.conf only")
