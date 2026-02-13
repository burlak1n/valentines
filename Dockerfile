FROM python:3.13-slim

WORKDIR /app

COPY pyproject.toml .
RUN pip install --no-cache-dir aiogram python-dotenv

COPY main.py .

CMD ["python", "main.py"]
