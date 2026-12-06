# Building and deploying with Jenkins

The [Jenkinsfile](../Jenkinsfile) at the root builds every exporter of the repository. With no
configuration it runs the tests and builds the Docker images. Pushing to a registry and deploying
to a server are switched on by Jenkins environment variables, so nothing about your network is
stored in git.

| Stage | What it does | When |
|-------|--------------|------|
| 1. Plan | which exporters this build handles, and what will be done with them | always |
| 2. Checks | no `.env` / `*.env` files in git; each exporter's tests in its own base image | always |
| 3. Build | `docker build`; with a registry, push `<registry>/<exporter>:<commit>` and `:latest` | exporters selected |
| 4. Deploy | copy the exporter to the server, `docker compose pull && up -d` | main branch, registry and server set |
| 5. Verify | wait until the container's healthcheck says `healthy`, else the build is UNSTABLE | after a deploy |

Other branches and pull requests only run the tests and build the images.

## One job for all exporters, or one job per exporter

Both use the same Jenkinsfile. Choose whichever fits your Jenkins:

* **One job for the repository** (recommended): a Multibranch Pipeline (or a Pipeline from SCM)
  with the script path `Jenkinsfile`. A build handles only the exporters whose folder changed
  since the last successful build, so a change to one exporter does not rebuild the others.
* **One job per exporter**: create a job named exactly after the exporter's folder, for example
  `cyprus-dams-exporter`, with the same repository and script path `Jenkinsfile`. That job handles
  only its own exporter, and only when its folder changed. Use this for separate build history,
  permissions or notifications per exporter.

On top of that, every build can be started by hand with the `EXPORTERS` parameter:

| `EXPORTERS` | Handles |
|-------------|---------|
| `changed` (default) | exporters whose folder changed since the last successful build; all of them on the first build or when the `Jenkinsfile` changed |
| `all` | every exporter (every folder with a `Dockerfile`) |
| `cyprus-dams-exporter,tplink-deco-exporter` | the named exporters |

`PUSH` and `DEPLOY` (both on by default) skip the push or the deploy for one build.

## Configuration

Set these once as environment variables in Jenkins (**Manage Jenkins → System → Global
properties → Environment variables**, or on a folder or agent). All are optional.

| Variable | Example | Meaning |
|----------|---------|---------|
| `EXPORTERS_AGENT_LABEL` | `docker` (default) | Label of agents with Docker. |
| `EXPORTERS_REGISTRY` | `registry.example.com:5000/exporters` | Registry (and optional path) to push images to. Unset: build only. |
| `EXPORTERS_REGISTRY_CREDENTIALS` | `registry-login` | ID of a *Username with password* credential, if the registry needs a login. |
| `EXPORTERS_PLATFORMS` | `linux/amd64,linux/arm64` | Build multi-arch images with `docker buildx`, for example to run on a Raspberry Pi. Unset: the agent's own platform. Needs a registry. |
| `EXPORTERS_DEPLOY_HOST` | `monitoring.example.lan` | Server to deploy to over SSH. Unset: no deploy. Needs a registry. |
| `EXPORTERS_DEPLOY_USER` | `deploy` | SSH user on that server, allowed to run `docker`. |
| `EXPORTERS_SSH_CREDENTIALS` | `deploy-ssh` | ID of an *SSH Username with private key* credential for it. |
| `EXPORTERS_DEPLOY_DIR` | `/opt/exporters` (default) | Each exporter goes to `<dir>/<exporter>` on the server. |

Plugins: Pipeline and Git; SSH Agent for the deploy; Credentials Binding for a registry login.
The agent needs Docker, and its workspace must be on the same machine as its Docker daemon (the
tests mount the exporter's folder into a container).

## Settings and passwords on the server

The deploy copies the exporter's code, `docker-compose.yml` and the `*.example` templates to
`<EXPORTERS_DEPLOY_DIR>/<exporter>`. It never sends or overwrites `.env`, `router.env` or
`deco.env`. Those hold your addresses and passwords, and are created on the server by hand once:

```sh
cd /opt/exporters/sagemcom-router-exporter
cp .env.example .env && cp router.env.example router.env
nano .env router.env            # your router address, login and password
```

Until they exist, the deploy of that exporter fails, names the missing files, and leaves the
templates in place. The other exporters of the same build still deploy.

The server pulls images from the registry, so its Docker must be able to reach the registry. For a
plain-HTTP registry, add it to `insecure-registries` in `/etc/docker/daemon.json`. For a registry
with a login, run `docker login` once.

## Multi-arch images

`EXPORTERS_PLATFORMS` builds with a `docker buildx` builder named `exporters`, created on first
use. Building for a platform other than the agent's own needs QEMU on the agent, installed once:

```sh
docker run --privileged --rm tonistiigi/binfmt --install all
```

For a plain-HTTP registry, create the builder yourself with a BuildKit config that marks it
insecure, before the first build:

```sh
cat > buildkitd.toml <<'EOF'
[registry."registry.example.com:5000"]
  http = true
  insecure = true
EOF
docker buildx create --name exporters --driver docker-container --config buildkitd.toml
```
