FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DOUBAO_WORK_HOST=0.0.0.0 \
    DOUBAO_WORK_PORT=18789

WORKDIR /app
COPY pyproject.toml README.md CHANGELOG.md ./
COPY THIRD_PARTY_NOTICES.md ./
COPY licenses ./licenses
COPY doubao_work2api ./doubao_work2api
COPY scripts ./scripts
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -i "$PIP_INDEX_URL" .

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /app/accounts /app/data \
    && chown -R app:app /app
USER app

EXPOSE 18789
CMD ["python", "-m", "doubao_work2api"]
