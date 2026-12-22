FROM sandreas/m4b-tool:latest

# m4b-tool is Alpine-based, so use apk
RUN apk add --no-cache \
    python3 \
    py3-pip \
    inotify-tools \
    su-exec \
    bash \
    ffmpeg

# Create internal directories
RUN mkdir -p /library /config /config/logs /work

# Copy app
WORKDIR /app
COPY binder.py scan.py index_fix.py fix_index.py entrypoint.sh ./
RUN chmod +x entrypoint.sh

LABEL org.opencontainers.image.source="https://github.com/theprinceofspace/binder" \
      org.opencontainers.image.description="Merges multipart audiobooks into a single .m4b" \
      org.opencontainers.image.licenses="MIT"

# Healthcheck: file must be updated within 5 minutes
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD python3 -c "\
import os, time, sys; \
f='/config/health'; \
sys.exit(0 if os.path.exists(f) and time.time()-os.path.getmtime(f)<300 else 1)"

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python3", "/app/binder.py"]
