FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Exactly one process, never --workers or several replicas: the request limits towards
# Steam live in this process's memory. No migrations: the code creates its SQLite tables.
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8082"]
