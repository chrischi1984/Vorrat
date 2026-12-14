# Vorrat-Server: Python plus die Bausteine für Mitteilungen (Web Push)
FROM python:3.12-slim
RUN pip install --no-cache-dir pywebpush==2.5.0 tzdata
ENV TZ_NAME=Europe/Berlin
CMD ["python", "-u", "/app/server.py"]
