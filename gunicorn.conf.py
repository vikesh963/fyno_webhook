# Production (Linux):  gunicorn -c gunicorn.conf.py app.main:app
import multiprocessing
import os

bind = os.getenv("BIND", "127.0.0.1:8000")          # nginx in front
workers = int(os.getenv("WORKERS", multiprocessing.cpu_count()))
worker_class = "uvicorn_worker.UvicornWorker"        # uses uvloop + httptools when installed
backlog = 65535                                      # needs net.core.somaxconn >= 65535
worker_connections = 20000
keepalive = 30
timeout = 60
graceful_timeout = 30                                # lets each worker flush its buffer on stop
forwarded_allow_ips = os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1")  # trust nginx's X-Forwarded-For
accesslog = None                                     # access logs cost real throughput at this rate
errorlog = "-"
loglevel = "info"
