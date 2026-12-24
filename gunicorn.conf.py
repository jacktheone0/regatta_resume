# Loaded automatically by gunicorn; the start command stays `gunicorn app:app`.
#
# Threaded workers so one slow request doesn't block every other one (the
# default is a single sync worker). /admin/logs/stream answers and closes
# right away, so open admin tabs don't pin threads.
# workers stays at 1 on purpose: APScheduler runs inside the web process and
# a second worker would double-fire the weekly scraper.
worker_class = "gthread"
workers = 1
threads = 4
