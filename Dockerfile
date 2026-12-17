# Run the web UI in a container:
#   docker build -t calbot .
#   docker run --rm -p 8000:8000 --env-file .env calbot
# In a container `ant auth login` isn't available, so set ANTHROPIC_API_KEY in .env.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY calbot ./calbot
RUN pip install .

RUN useradd --create-home app
USER app

EXPOSE 8000
# Bind to all interfaces inside the container; publish the port to localhost only if you like (-p 127.0.0.1:8000:8000).
CMD ["python", "-m", "calbot", "--host", "0.0.0.0", "--port", "8000", "--no-browser"]
