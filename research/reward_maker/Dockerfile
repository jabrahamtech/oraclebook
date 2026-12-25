FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY oraclebook oraclebook
COPY research/reward_maker research/reward_maker
RUN pip install --no-cache-dir ".[polymarket]"
ENV PYTHONUNBUFFERED=1
