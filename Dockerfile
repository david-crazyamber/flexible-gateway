FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md ./
RUN mkdir -p flexgate && echo '__version__ = "0.0.0"' > flexgate/__init__.py \
    && pip install --no-cache-dir hatchling . \
    && rm -rf flexgate
COPY flexgate/ ./flexgate/
RUN pip install --no-cache-dir --no-build-isolation --no-deps .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/data FLEXGATE_CONFIG=/data/config.yaml
EXPOSE 9927
ENTRYPOINT ["flexgate", "run"]
