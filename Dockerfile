FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Bake the embedding model into the image so the first request never waits for a download.
ENV FASTEMBED_CACHE_PATH=/models
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/all-MiniLM-L6-v2')"
COPY tomato ./tomato
# Every service uses this same image; docker-compose picks the command.
CMD ["uvicorn", "tomato.gateway:app", "--host", "0.0.0.0", "--port", "8000"]
