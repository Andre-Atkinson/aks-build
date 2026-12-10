FROM python:3.14-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py wsgi.py ./
COPY templates/ templates/

ENV PORT=8080
EXPOSE 8080

# Production WSGI server, not Flask's dev server. --preload runs wsgi.py's
# init_db() once in the master before forking the workers.
CMD ["gunicorn", "--preload", "--workers", "2", "--bind", "0.0.0.0:8080", "wsgi:app"]
