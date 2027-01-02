# Python is named by its full version and the digest of the image: a tag such
# as `3.11-slim` moves, and a machine keeps the image it once pulled under it.
# Dependabot proposes each new version, for the three Python images of the
# project in one pull request: they must name the same one
# (cli/test_container_images.py).
FROM python:3.11.18-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d

WORKDIR /app

COPY services/market_data/requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore --upgrade pip==26.1.2
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt

COPY services/market_data/ ./market_data/

CMD ["python", "-u", "-m", "market_data.main"]
