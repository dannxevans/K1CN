FROM python:3.12-alpine
LABEL org.opencontainers.image.source="https://github.com/dannxevans/K1CN"
RUN pip install --no-cache-dir "websockets>=12,<16"
WORKDIR /app
COPY notifier.py .
ENV PYTHONUNBUFFERED=1
CMD ["python", "notifier.py"]
