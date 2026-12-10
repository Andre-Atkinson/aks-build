FROM python:3.14-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py wsgi.py ./
COPY templates/ templates/

# Run as an unprivileged user. A fixed numeric UID, not just a name, so
# Kubernetes can check runAsNonRoot without reading /etc/passwd, and so it
# matches runAsUser in the chart's deployment.yaml.
RUN groupadd --gid 10001 app && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app
USER 10001:10001

ENV PORT=8080
EXPOSE 8080

# Production WSGI server, not Flask's dev server. --preload runs wsgi.py's
# init_db() once in the master before forking the workers.
# --no-control-socket: gunicorn's admin socket (for gunicornc) isn't used here,
# and it would try to write under $HOME on a read-only root filesystem.
CMD ["gunicorn", "--preload", "--workers", "2", "--no-control-socket", "--bind", "0.0.0.0:8080", "wsgi:app"]
