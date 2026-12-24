# Helpdesk app image: Django + gunicorn. The same image runs the mail worker.
FROM python:3.13-slim-trixie

# WeasyPrint (PDF reports) needs Pango/HarfBuzz and some fonts.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b \
      fonts-dejavu-core fonts-liberation \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .

# Record the commit (shown in the sidebar; compared with the VM's checkout). Then drop .git.
RUN python -c "from config.version import write_build_version; write_build_version()" && rm -rf .git

# Static files are baked in and served by WhiteNoise. The key here is a
# throwaway for this one command; the real one comes from .env at runtime.
RUN HELPDESK_SECRET_KEY=build-only python manage.py collectstatic --noinput

RUN useradd --uid 10001 --home-dir /app --no-create-home helpdesk \
 && mkdir -p /data/media && chown helpdesk /data/media
USER helpdesk
# /app isn't writable: Fontconfig (PDF reports) keeps its cache in /tmp instead of
# complaining on every report and starting cold each time.
ENV HELPDESK_MEDIA_ROOT=/data/media XDG_CACHE_HOME=/tmp/cache

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["web"]
