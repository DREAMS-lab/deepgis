"""Settings for the fleet page run on its own, next to the vehicles' networks (not the main DeepGIS site)."""
import os
from pathlib import Path

DATA = Path(os.environ.get('FLEET_DATA', '/data'))
SECRET_KEY = os.environ['SECRET_KEY']
DEBUG = False
ALLOWED_HOSTS = [h.strip() for h in os.environ['ALLOWED_HOSTS'].split(',') if h.strip()]
FLEET_CONFIG = os.environ.get('FLEET_CONFIG', '/config/fleet.json')
FLEET_DEBUG_DIR = os.environ.get('FLEET_DEBUG_DIR', '/debug')

INSTALLED_APPS = ['django.contrib.auth', 'django.contrib.contenttypes', 'django.contrib.sessions',
                  'deepgis_xr.apps.fleet', 'deepgis_xr.apps.inventory']
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]
ROOT_URLCONF = 'fleet_site.urls'
TEMPLATES = [{'BACKEND': 'django.template.backends.django.DjangoTemplates', 'APP_DIRS': True,
              'DIRS': [Path(__file__).parent / 'templates'],
              'OPTIONS': {'context_processors': ['django.template.context_processors.request',
                                                 'django.contrib.auth.context_processors.auth']}}]
DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': DATA / 'fleet.sqlite3'}}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
USE_TZ = True

LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'fleet:page'
LOGOUT_REDIRECT_URL = 'login'
SESSION_COOKIE_NAME = 'fleet_sessionid'
CSRF_COOKIE_NAME = 'fleet_csrftoken'
SESSION_COOKIE_AGE = 12 * 3600
SESSION_COOKIE_SAMESITE = CSRF_COOKIE_SAMESITE = 'Strict'
CSRF_COOKIE_HTTPONLY = True
DATA_UPLOAD_MAX_MEMORY_SIZE = 16 * 1024
# Plain HTTP on private addresses: this header would only produce a browser warning.
SECURE_CROSS_ORIGIN_OPENER_POLICY = None

LOGGING = {'version': 1, 'disable_existing_loggers': False,
           'formatters': {'t': {'format': '{asctime} {levelname} {name}: {message}', 'style': '{'}},
           'handlers': {'console': {'class': 'logging.StreamHandler', 'formatter': 't'}},
           'root': {'handlers': ['console'], 'level': 'INFO'}}
