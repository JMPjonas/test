FROM lizardbyte/themerr@sha256:869f43f66f9aa7057c83f4f599991928935da51627533f047e4ff6416a2fa4ab
USER root
RUN apk add --no-cache python3 py3-cryptography
COPY start.py /app/ha-themerr/start.py
COPY ingress.py /app/ha-themerr/ingress.py
COPY movie_organizer.py /app/ha-themerr/movie_organizer.py
WORKDIR /app/ha-themerr
ENTRYPOINT ["python3", "/app/ha-themerr/start.py"]
HEALTHCHECK --start-period=120s --interval=30s --timeout=5s CMD python3 /app/ha-themerr/start.py --healthcheck
