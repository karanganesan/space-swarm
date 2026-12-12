FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY groundseg ./groundseg
COPY spacerace-docs ./spacerace-docs
RUN pip install --no-cache-dir .
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "groundseg", "status"]
