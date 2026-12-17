FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    EXPOSURE_DB=/data/exposure.sqlite3
WORKDIR /app
COPY app.py /app/app.py
COPY legacy_stage1.py /app/legacy_stage1.py
COPY legacy_stage3.py /app/legacy_stage3.py
RUN mkdir -p /data && chmod 700 /data
EXPOSE 8080
CMD ["python", "/app/app.py"]
