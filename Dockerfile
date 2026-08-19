# OdooShift application image.
#
# READ THIS BEFORE USING IT. Running the app in a container requires giving it
# the host's Docker socket, because the VALIDATE stage spawns sibling Odoo and
# Postgres containers. A mounted Docker socket is equivalent to root on the
# host. `deploy/odooshift.service` (systemd on the host) avoids that entirely and
# is the documented path -- see deploy/DEPLOY.md.
#
# The sandbox itself works either way: it uploads modules with `put_archive`
# rather than bind-mounting host paths, so it does not care whether its caller
# is containerised.

FROM python:3.12-slim-bookworm

# The docker *client* is not needed -- the app speaks to the daemon over the
# socket via the Python SDK -- so nothing extra is installed here. Keeping the
# image free of a container runtime limits what a compromise inside it can do.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first, so a source change does not reinstall them.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

# Artifacts and the SQLite database live here; mount a volume over it or every
# job and account disappears when the container is replaced.
RUN mkdir -p /app/data && useradd --system --uid 10001 odooshift \
    && chown -R odooshift:odooshift /app/data
VOLUME ["/app/data"]

# Runs unprivileged. Note this does NOT protect the host once the Docker socket
# is mounted in: whoever can reach that socket can start a privileged container.
USER odooshift

EXPOSE 8000

# ONE worker, deliberately: the SSE event bus and running-job registry are
# in-process, so a second worker would serve clients that see no events.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--proxy-headers", "--timeout-keep-alive", "75"]
