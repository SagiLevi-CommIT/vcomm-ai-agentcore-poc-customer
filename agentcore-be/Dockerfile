FROM --platform=linux/arm64 public.ecr.aws/docker/library/python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ /app/

ENV PYTHONUNBUFFERED=1
ENV CONFIG_SECRET_REGION=us-east-2
ENV ATHENA_DATABASE=vcomm_analytics
ENV ATHENA_WORKGROUP=vcomm-analytics
ENV ATHENA_REGION=us-east-2

EXPOSE 8080

CMD ["python", "agentcore_agent.py"]
