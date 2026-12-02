FROM python:3.12-slim
RUN pip install --no-cache-dir "psycopg[binary]==3.2.3"
WORKDIR /app
COPY kassist /app/kassist
RUN printf '#!/usr/local/bin/python\nimport sys\nfrom kassist.cli import main\nsys.exit(main())\n' > /usr/local/bin/kassist \
 && chmod 755 /usr/local/bin/kassist
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
USER nobody
CMD ["kassist", "idle"]
