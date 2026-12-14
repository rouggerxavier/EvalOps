FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
COPY . .
RUN python -m pip install --no-cache-dir -c requirements.lock .
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
