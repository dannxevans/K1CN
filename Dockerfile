FROM python:3.12-alpine
LABEL org.opencontainers.image.source="https://github.com/dannxevans/K1CN"
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ai.py alerts.py chamber.py notifier.py overnight.py pauses.py push.py rules.py server.py thermals.py web.html ./
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
VOLUME /data
EXPOSE 8099
CMD ["python", "notifier.py"]
