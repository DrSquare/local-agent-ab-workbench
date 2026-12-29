# Agent images for the Docker and Kubernetes sandboxes

The workbench starts the agent inside the image with the same command it would run locally
(from the harness profile), so an image needs:

- the agent CLI on `PATH` (`pi`, `hermes`, `openclaw`, or your own),
- `sh` and `tar` (the Kubernetes sandbox copies the workspace in and out with `tar`).

At run time the task workspace is at `/workspace` (the working directory) and the prompt
files, tool list and agent state directory are under `/agentab`.

| Agent | Image |
|---|---|
| pi | `docker/pi/Dockerfile` (`docker build -t agent-ab/pi:0.74.2 docker/pi`) |
| Hermes, OpenClaw | Start from their own install instructions (https://hermesagent.com/docs, https://docs.openclaw.ai) and make sure `sh` and `tar` are present. These Dockerfiles are not provided because neither agent could be installed and tested here. |

For Azure Kubernetes Service, build into Azure Container Registry:

```bash
az acr build --registry <acr-name> --image agent-pi:0.74.2 docker/pi
```
