FROM python:3.11-slim

WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn requests opencc-python-reimplemented
COPY scraper_api.py .

EXPOSE 7879
CMD ["uvicorn", "scraper_api:app", "--host", "0.0.0.0", "--port", "7879"]
