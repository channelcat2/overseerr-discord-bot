FROM python:3.12-alpine
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py api.py progress.py config.py import_requestrr.py ./
CMD ["python", "-u", "bot.py"]
