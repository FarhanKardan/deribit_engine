# Use Python 3.11 slim image for smaller size
FROM python:3.12-slim

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONPATH=/app
# Unbuffered + no .pyc keeps container logs live and the image clean.
ENV TZ=UTC

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Create logs directory
RUN mkdir -p logs

# Create non-root user for security
RUN useradd --create-home --shell /bin/bash app && \
    chown -R app:app /app
USER app

EXPOSE 8787

# A health check that only proves the interpreter starts proves nothing - the
# container would report healthy with a dead feed and a halted engine. This
# asks the control panel whether it is actually serving.
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/api/meta', timeout=5).status==200 else 1)" \
    || exit 1

# Default command - PAPER mode by default; override in docker-compose or at
# `docker run` to pass --live --confirm-live plus your chosen strategies/risk
# limits (see run_engine.py --help). Never bake --live into an image default.
CMD ["python", "run_engine.py", "--currency", "BTC", "--strategies", "short_put,bull_put_spread,bull_call_spread,iron_condor"]