FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

# Debian trixie security fixes for packages already in the verified base.
RUN apt-get update \
 && apt-get install -y --only-upgrade --no-install-recommends --no-remove \
     libc-bin=2.41-12+deb13u6 \
     libc6=2.41-12+deb13u6 \
     libssl3t64=3.5.10-1~deb13u1 \
     libzstd1=1.5.7+dfsg-1+deb13u1 \
     login.defs=1:4.17.5-0+deb13u1 \
     openssl=3.5.10-1~deb13u1 \
     openssl-provider-legacy=3.5.10-1~deb13u1 \
     passwd=1:4.17.5-0+deb13u1 \
 && test -z "$(dpkg --audit)" \
 && rm -rf /var/lib/apt/lists/*


WORKDIR /app

# stdlib-only — no pip install. Runtime receipts and ledgers are deliberately
# excluded from the image; production state lives only on the mounted volume.
COPY server/ /app/server/
COPY web/ /app/web/
COPY scripts/ /app/scripts/
COPY content/ /app/content/

# Non-root user — defense in depth for any future RCE class bug.
RUN useradd --create-home --shell /usr/sbin/nologin --uid 10001 orpho \
 && chown -R orpho:orpho /app
USER orpho

# Bind dependency inventory to the actual built image without exposing customer data.
RUN python3 scripts/runtime_inventory.py

ENV HOST=0.0.0.0
ENV PORT=8080
ENV PYTHONUNBUFFERED=1
ENV ORPHO_DATA_DIR=/app/data

EXPOSE 8080

CMD ["bash", "scripts/init_volume.sh"]
