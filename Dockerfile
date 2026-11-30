FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
RUN mkdir -p /var/lib/global-id && chown 10001:10001 /var/lib/global-id
COPY app.py etl.py verify_db.py verify.sql /app/
COPY --chown=10001:10001 case.sqlite /var/lib/global-id/case.sqlite

USER 10001:10001
EXPOSE 8501
CMD ["python", "app.py", "--db", "/var/lib/global-id/case.sqlite", "--host", "0.0.0.0", "--port", "8501", "--no-browser"]


