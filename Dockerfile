FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# A fresh named volume copies the owner of /data from the image, so the hub can write it.
RUN useradd --uid 10001 --no-create-home hub && mkdir /data && chown hub /data
COPY hub.py ui.html ./
USER hub

ENV PYTHONUNBUFFERED=1 HUB_DB=/data/hub.db HUB_PORT=7777
EXPOSE 7777
CMD ["python", "hub.py"]
