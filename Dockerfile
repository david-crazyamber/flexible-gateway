FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY flexgate/ ./flexgate/
RUN pip install --no-cache-dir .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/data FLEXGATE_CONFIG=/data/config.yaml
EXPOSE 9927
ENTRYPOINT ["flexgate", "run"]
