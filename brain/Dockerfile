# CLAWD ASV-1 brain service (Meta Mesh for the Brain + complete demo site).
# NOTE: Railway builds with the REPO ROOT as context even when dockerfilePath
# points into brain/, so every COPY path is prefixed with brain/.
FROM python:3.12-slim
WORKDIR /app
COPY brain/requirements-api.txt ./requirements-api.txt
RUN pip install --no-cache-dir -r requirements-api.txt
COPY brain/solana_robot_harness ./solana_robot_harness
COPY brain/docs ./docs
COPY brain/demo_site ./demo_site
COPY brain/hardware_site ./hardware_site
COPY brain/pay_site ./pay_site
COPY brain/mcp_site ./mcp_site
ENV PYTHONUNBUFFERED=1
CMD ["sh", "-c", "uvicorn solana_robot_harness.api:app --host 0.0.0.0 --port ${PORT:-8000}"]
