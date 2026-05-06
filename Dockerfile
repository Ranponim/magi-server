FROM python:3.11-slim

# Set work directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libxml2-dev \
    libxslt-dev \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Set environment variables
ENV PYTHONPATH=/app/scripts
ENV PYTHONUNBUFFERED=1
ENV WORK_DIR=/tmp/proofread_jobs

# Create work directory
RUN mkdir -p /tmp/proofread_jobs && chmod 777 /tmp/proofread_jobs

# Expose ports: FastAPI(8000) + MCP SSE(8001)
EXPOSE 8000 8001

# Default command: FastAPI(8000)와 MCP SSE(8001)를 동시 실행
# 어느 한쪽이 죽으면 wait -n이 즉시 반환 → 컨테이너 종료 → restart: always로 복구
CMD ["bash", "-c", "python scripts/proofread_server.py & PID1=$!; python scripts/mcp_server.py & PID2=$!; wait -n $PID1 $PID2; exit 1"]
