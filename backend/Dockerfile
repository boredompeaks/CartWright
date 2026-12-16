# Production image for the Django backend; build with backend/ as the context
# so the sibling .dockerignore applies: docker build -t cartwright-backend backend
# Multi-stage so the runtime image carries installed packages only, no build
# residue. All configuration is environment-driven; no secret is baked in.

FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build

# Dependencies first, so ordinary source edits do not re-run pip. --prefix
# installs into a private tree copied over /usr/local (where the base image's
# interpreter lives), keeping shebangs and site-packages paths valid.
# Prod lock only (#101): the full lock carries dev tools whose mutmut->pony
# chain refuses Python 3.15, and no app code imports them.
COPY requirements-prod.lock ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir --prefix=/install -r requirements-prod.lock

FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# PostgreSQL client tools for the in-image backup and restore drill
# (scripts/backup.sh, scripts/restore-drill.sh): backup_db shells out to
# pg_dump, and pg_dump refuses a server newer than itself, so the client
# major must match the release database (PostgreSQL 18). PGDG is the only
# source of a PG18 client for trixie; the package version is pinned exactly,
# like the Python lock, and only the client is installed - no server. The
# pin and its major are enforced by tests/test_postgres_client_contract.py.
RUN install -d /usr/share/postgresql-common/pgdg \
    && python -c "import urllib.request; urllib.request.urlretrieve('https://www.postgresql.org/media/keys/ACCC4CF8.asc', '/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc')" \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-18=18.7-1.pgdg13+5 \
    && rm -rf /var/lib/apt/lists/*

# Dependency tree from the builder, on the interpreter location it was
# installed for; pip's upgrade and any build tooling stay behind.
COPY --from=builder /install /usr/local

COPY . ./

# Assets are gathered at build time and served by whitenoise from the app
# process, so the image needs no separate web server or object store.
#
# The env below is BUILD-TIME ONLY, and it exists because this layer is a
# non-debug boot like any other: the SPEC-22-03 [R-22.3] guards refuse to
# import a DJANGO_DEBUG=false app that cannot declare an environment, a usable
# DATABASE_URL, explicit hosts/origins and a secret key - so without these keys
# `docker build` itself exits 1 and no image can be produced. None of it is a
# real credential or a real database:
#   DJANGO_ENV=ci             a build layer is not a deployment; the runtime
#                             environment is injected by compose (or the
#                             platform's env), never inherited from here
#   DJANGO_SECRET_KEY         a fixed non-secret placeholder, and NOT the key
#                             the container runs with - that comes from the
#                             environment as DJANGO_SECRET_KEY at runtime
#   DATABASE_URL              a throwaway sqlite path under /tmp that nothing
#                             creates or reads: collectstatic opens no
#                             connection, but the guard cannot know that, and
#                             an explicit sqlite:// URL is honoured in any
#                             environment
#   DJANGO_ALLOWED_HOSTS /    the localhost values the guard would otherwise
#   CSRF_TRUSTED_ORIGINS      refuse outright; no request is ever served
#                             while the image is being built
#   TOTP_ENCRYPTION_KEY       a build-only placeholder (urlsafe base64 of 32
#                             zero-value bytes) that decrypts nothing, and NOT
#                             a deployment's key: the at-rest guard refuses a
#                             non-debug boot without one (PRISTINE-13d2a), and
#                             this layer is one. The runtime container gets the
#                             real key from compose/the platform.
# backend/tests/test_deployment_contract.py pins this layer by parsing it out
# of this file and booting the app with exactly this env, and by refusing
# again when any one key is dropped.
RUN DJANGO_DEBUG=false \
    DJANGO_ENV=ci \
    DJANGO_SECRET_KEY=collectstatic-build-only-not-a-real-secret \
    DJANGO_ALLOWED_HOSTS=localhost \
    CSRF_TRUSTED_ORIGINS=http://localhost:3000 \
    DATABASE_URL=sqlite:////tmp/build.sqlite3 \
    TOTP_ENCRYPTION_KEY=QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUE= \
    DJANGO_STATIC_ROOT=/app/staticfiles \
    python manage.py collectstatic --noinput

# Non-root runtime; only /app/media needs write access (upload volume).
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/media \
    && chown -R appuser:appuser /app/media /app/staticfiles
USER appuser

# Default port; platforms that inject $PORT are served on it via the CMD.
ENV PORT=8000
EXPOSE 8000

# Probe the app's own /health/ (DB + media mount; 503 while degraded), so a
# degraded storefront reports unhealthy, not merely "process is up".
# Host is the first ALLOWED_HOSTS entry (an unlisted Host is a 400) and
# X-Forwarded-Proto keeps SECURE_SSL_REDIRECT from bouncing the loopback probe
# to an https:// the container does not serve. docker-compose.yml defines its
# own healthcheck with its own timings.
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import os, sys, urllib.request; \
host = (os.environ.get('DJANGO_ALLOWED_HOSTS') or '127.0.0.1').split(',')[0].strip(); \
req = urllib.request.Request('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health/', headers={'Host': host, 'X-Forwarded-Proto': 'https'}); \
sys.exit(0 if urllib.request.urlopen(req, timeout=5).status == 200 else 1)"

# Shell form so $PORT expands at container start; --bind 0.0.0.0 makes the
# port reachable outside, and --access-logfile - keeps logs on stdout.
# Capacity (issue #64): workers/threads are env-tunable without a rebuild
# (GUNICORN_WORKERS/GUNICORN_THREADS, defaults 3 x 4 = 12 concurrent requests
# and at most 12 web DB connections, vs Postgres' default 100
# max_connections; arithmetic in backend/docs/deploy-runbook.md, pinned by
# tests/test_gunicorn_threads_contract.py). The shared scripts/gunicorn-web.sh
# (also the Procfile web command) refuses zero/non-positive counts before
# binding (PR285-devin).
CMD ["sh", "-c", "exec sh scripts/gunicorn-web.sh"]
