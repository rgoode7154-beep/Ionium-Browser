FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BROWSER_DATA=/data \
    DOGE_BIND_HOST=0.0.0.0

WORKDIR /app

RUN groupadd --gid 1000 doge \
    && useradd --uid 1000 --gid doge --create-home doge

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY Main.py .
COPY templates ./templates
COPY static ./static

USER 1000:1000

EXPOSE 5000

CMD ["python", "Main.py"]
