# syntax=docker/dockerfile:1.7
ARG OMI_BACKEND_IMAGE=omi-backend

FROM ${OMI_BACKEND_IMAGE}

USER root
COPY . /opt/scheduler/
RUN chmod -R a+rX /opt/scheduler

USER omi

ENV PYTHONPATH="/app:/opt/scheduler" \
    SCHEDULER_PORT=8099

EXPOSE 8099

HEALTHCHECK --interval=5s --timeout=3s --start-period=15s --retries=12 \
  CMD curl -fsS "http://127.0.0.1:${SCHEDULER_PORT:-8099}/health" >/dev/null || exit 1

CMD ["python3", "/opt/scheduler/scheduler.py"]
