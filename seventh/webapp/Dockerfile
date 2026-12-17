# Лабораторная работа 7 — веб-приложение для работы с БД bookstore.
# Образ упаковывает приложение, зависимости и файл конфига (config.json).

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONUTF8=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

WORKDIR /app

# Сначала зависимости — слой кэшируется при пересборке
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Код приложения и файл конфига
COPY app.py config.json ./
COPY templates/ ./templates/

# Запуск не от root + каталог для логов
RUN useradd --create-home appuser \
    && mkdir -p /app/logs \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# Команда автозапуска приложения при старте контейнера
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "app:app"]
