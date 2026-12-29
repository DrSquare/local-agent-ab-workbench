# pi coding agent image for the workbench's docker and kubernetes sandboxes.
#
#   docker build -t agent-ab/pi:0.74.2 docker/pi
#   # Azure: az acr build -r <acr-name> -t agent-pi:0.74.2 docker/pi
#
# The sandboxes need only three things from an agent image: the agent CLI, sh, and tar.
FROM node:22-bookworm-slim

ARG PI_VERSION=0.74.2
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git ripgrep tar \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g "@earendil-works/pi-coding-agent@${PI_VERSION}" \
 && npm cache clean --force

# Run as the image's unprivileged node user; /workspace and /agentab are mounted or
# copied in by the workbench at run time.
USER node
WORKDIR /workspace
ENTRYPOINT []
CMD ["pi", "--help"]
