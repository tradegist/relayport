# Python is named by its full version and the digest of the image: a tag such
# as `3.11-slim` moves, and a machine keeps the image it once pulled under it.
# Dependabot proposes each new version, for the three Python images of the
# project in one pull request: they must name the same one
# (cli/test_container_images.py).
FROM python:3.15.3-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

WORKDIR /app

COPY services/market_data/requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore --upgrade pip==26.1.2
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt

COPY services/market_data/ ./market_data/

CMD ["python", "-u", "-m", "market_data.main"]
