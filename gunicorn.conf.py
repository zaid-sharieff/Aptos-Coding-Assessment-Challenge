import os


bind = "0.0.0.0:8000"
try:
    workers = len(os.sched_getaffinity(0))
except (AttributeError, OSError):
    workers = os.cpu_count() or 1

threads = 1
preload_app = True
worker_tmp_dir = "/dev/shm"
