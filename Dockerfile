FROM python:3.12-slim

WORKDIR /app

# Libraries first: this layer is cached until requirements.txt changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# The benchmark database is not in git, so build it into the image (Save to benchmark needs it).
RUN python -m benchmark.data_generator

# Infrlo provides one public HTTPS container, so run the API and dashboard
# together. Streamlit is the public process; the dashboard talks to the API
# over localhost inside the same container.
COPY deploy/start.sh /app/deploy/start.sh
RUN chmod +x /app/deploy/start.sh
EXPOSE 8080
