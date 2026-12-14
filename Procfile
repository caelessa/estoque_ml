web: gunicorn --no-control-socket --workers 1 --worker-class sync --timeout 90 --max-requests 300 --max-requests-jitter 30 app:app
