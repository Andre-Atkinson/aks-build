"""gunicorn entry point. Runs init_db() once in the master process (with
--preload) before workers fork, so the database retry loop happens once rather
than per worker - Flask's built-in server is for local development only."""

from app import app, init_db

init_db()
