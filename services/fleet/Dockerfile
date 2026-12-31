# Build from the repository root: docker build -f services/fleet/Dockerfile .
# Holds only the fleet app, not the rest of deepgis_xr (whose package imports celery and GDAL).
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app DJANGO_SETTINGS_MODULE=fleet_site.settings
COPY services/fleet/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && useradd --uid 1001 fleet && mkdir /data && chown fleet /data
WORKDIR /app
RUN mkdir -p deepgis_xr/apps && touch deepgis_xr/__init__.py deepgis_xr/apps/__init__.py
COPY deepgis_xr/apps/fleet deepgis_xr/apps/fleet
COPY deepgis_xr/apps/inventory deepgis_xr/apps/inventory
COPY services/fleet/fleet_site fleet_site
USER fleet
EXPOSE 8096
HEALTHCHECK --interval=30s --timeout=4s CMD python -c "import urllib.request,os;urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8096/healthz',headers={'Host':os.environ['ALLOWED_HOSTS'].split(',')[0]}),timeout=3)"
# One worker: live status, frames and the login limit are kept in the process.
CMD ["sh", "-c", "django-admin migrate --noinput -v0 && exec gunicorn fleet_site.wsgi --bind 0.0.0.0:8096 --workers 1 --threads 12 --timeout 90"]
