FROM public.ecr.aws/docker/library/python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends wget curl && rm -rf /var/lib/apt/lists/*

COPY requirements_streamlit.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ /app/

EXPOSE 8501 8080

ENV STREAMLIT_SERVER_PORT=8501
ENV STREAMLIT_SERVER_ADDRESS=0.0.0.0
ENV STREAMLIT_SERVER_HEADLESS=true
ENV PYTHONUNBUFFERED=1
ENV AGENTCORE_RUNTIME_ARN="arn:aws:bedrock-agentcore:us-east-2:095128162384:runtime/VcommPocBackendRuntime-MT7IeO8GKG"
ENV AWS_DEFAULT_REGION=us-east-2

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD wget --no-verbose --tries=1 --spider http://localhost:8501/_stcore/health || exit 1

CMD ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0"]
