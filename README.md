# GitHub Actions JIT Dispatcher

A lightweight, single-file dispatcher that monitors your GitHub repositories for queued Actions jobs and spawns ephemeral JIT (Just-In-Time) runners inside Docker containers.

## Why?

GitHub Actions' free tier includes 2,000 minutes/month for private repos. If you exceed that, you either pay or self-host. This project lets you run a single dispatcher process on any Linux machine that automatically:

1. **Discovers** your repos whose workflows target `self-hosted` runners (no manual config needed)
2. **Detects** queued jobs via the GitHub API
3. **Spawns** ephemeral Docker containers as JIT runners
4. **Cleans up** automatically when jobs finish (`docker run --rm`)

No Kubernetes. No Actions Runner Controller. Just Python + Docker.

## Architecture

```
┌─────────────────────────────────────────────┐
│  dispatcher.py (systemd service)            │
│                                             │
│  Poll GitHub API ──► Queued job found?      │
│                         │                   │
│                         ▼                   │
│              docker run --rm                │
│              ┌──────────────────┐           │
│              │ ghactions-runner │           │
│              │ (ephemeral)      │           │
│              └──────────────────┘           │
│              Container auto-removed on exit  │
└─────────────────────────────────────────────┘
```

**Key design decisions:**

- **JIT runners** — each job gets a fresh runner via GitHub's `generate-jitconfig` API. No persistent registration needed.
- **Docker isolation** — jobs run in containers, not on the host. Clean environment every time.
- **Adaptive polling** — interval auto-adjusts based on repo count to stay within API rate limits: `max(10, ceil(3600 × (N+2) / budget))` seconds.
- **Dynamic repo discovery** — every hour, repos whose workflow files mention the `self-hosted` label are selected. Repos that only use GitHub-hosted runners are never polled, and a repo's workflow files are re-read only after it has been pushed.
- **Fair, but not idle** — each poll cycle first gives every waiting repo a runner, then shares the remaining free slots among the repos that still have queued jobs. One slot stays open for a repo that shows up later.
- **Shares the rate limit politely** — the REST limit (5,000/hour) belongs to your account, not to the dispatcher. When fewer than `RATE_LIMIT_RESERVE` requests remain, or a request is rate limited, the dispatcher stops calling the API until the reset time.

## Quick Start

### 1. Create a GitHub Personal Access Token

Create a [fine-grained PAT](https://github.com/settings/tokens?type=beta) with:
- **Repository access**: All repositories (or select specific ones)
- **Permissions**: Actions (Read and Write), Administration (Read and Write)

### 2. Build the runner image

```bash
docker build -t ghactions-runner:latest .
```

To override the runner version, set both arguments using the Linux x64 archive and its SHA-256 from the [official release](https://github.com/actions/runner/releases). Test the candidate with one JIT job before tagging it as latest.

```bash
docker build --build-arg RUNNER_VERSION="$version" --build-arg RUNNER_SHA256="$sha256" -t ghactions-runner:candidate .
```

### 3. Run the dispatcher

```bash
export GITHUB_TOKEN="ghp_xxxxxxxxxxxx"
export GITHUB_OWNER="your-username"

python3 dispatcher.py
```

### 4. Update your workflows

Change `runs-on` in your workflow files:

```yaml
jobs:
  build:
    runs-on: [self-hosted, linux, x64]
```

That's it. The dispatcher will detect queued jobs and spawn containers automatically.

## Configuration

All configuration is via environment variables:

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `GITHUB_TOKEN` | Yes | — | GitHub PAT with `repo` + `actions` scope |
| `GITHUB_OWNER` | Yes | — | GitHub username or organization |
| `RUNNER_IMAGE` | No | `ghactions-runner:latest` | Docker image for runners |
| `MAX_CONCURRENT` | No | `10` | Maximum parallel runner containers |
| `REPOS_REFRESH_SEC` | No | `3600` | Repo discovery interval (seconds) |
| `API_BUDGET_PER_HOUR` | No | `1500` | GitHub API call budget per hour for polling |
| `RATE_LIMIT_RESERVE` | No | `1000` | Pause until the reset when fewer requests than this remain |
| `MAX_PER_REPO_PER_CYCLE` | No | `1` | Runners a repo may take before every other waiting repo has been served |
| `BURST_RESERVE` | No | `1` (`0` if `MAX_CONCURRENT` < 4) | Slots that a repo which already has a runner may not take |
| `RUNNER_LABELS` | No | `self-hosted,linux,x64` | Comma-separated runner labels |
| `DOCKER_SOCKET` | No | `/var/run/docker.sock` | Path to Docker socket |
| `DOCKER_SOCKET_REPOS` | No | *(empty)* | Comma-separated repos allowed to mount the Docker socket. **Empty means no repo gets it.** |
| `RUNNER_MEMORY` | No | `8g` | Memory cap per runner container |
| `RUNNER_CPUS` | No | `4` | CPU cap per runner container |
| `RUNNER_PIDS_LIMIT` | No | `2048` | Process cap per runner container |

## Security: the Docker socket is root on the host

Mounting `/var/run/docker.sock` into a runner gives that job root on the host.
Any workflow step can then run `docker run -v /:/host alpine cat /host/etc/shadow`,
and container isolation buys you nothing.

This matters because of who writes the code a runner executes:

- A **public** repository accepts pull requests from forks.
- A `pull_request` workflow runs the workflow file **from the pull request's head**,
  and its build/test steps run the contributor's code.
- GitHub does not pass repository secrets to fork pull requests, but it does not
  need to — with the socket mounted, the job can read them off the host directly.

So the socket is denied by default. List a repository in `DOCKER_SOCKET_REPOS`
only when both of these hold:

1. The repository genuinely builds container images in CI.
2. The repository does not run workflows on code from outside contributors
   (private, or with fork pull request runs requiring approval every time).

Also review GitHub's *Settings → Actions → Fork pull request workflows* for every
public repository this dispatcher serves. The default, "require approval for
first-time contributors", stops running a contributor's code only until their
first pull request is merged.


## Running as a systemd Service

Copy the template and edit it:

```bash
sudo cp jit-dispatcher.service /etc/systemd/system/
sudo systemctl edit jit-dispatcher.service  # add your env vars
sudo systemctl enable --now jit-dispatcher.service
```

See `jit-dispatcher.service` for the template. Set your environment variables in an override or an `EnvironmentFile`.

> **Tip:** The service uses `KillMode=process` so that restarting the dispatcher doesn't kill running containers.

## Customizing the Runner Image

The included `Dockerfile` provides a batteries-included image with:

- Node.js 22
- Python 3.12
- Azure CLI
- GitHub CLI
- Docker CLI (for workflows that build/push images)

To add your own tools, extend the Dockerfile:

```dockerfile
FROM ghactions-runner:latest
USER root
RUN apt-get update && apt-get install -y your-tool
USER runner
```

## How It Works

1. **Repo Discovery** — Every hour by default (`REPOS_REFRESH_SEC`), lists your repos with `/user/repos` and reads the files in `.github/workflows` to find the ones that target self-hosted runners. New repos are picked up at the next refresh.

2. **Job Detection** — For each repo, checks `/actions/runs` for queued/in-progress runs, then `/actions/runs/{id}/jobs` for queued jobs matching the configured labels.

3. **JIT Config** — Calls `generate-jitconfig` to get a one-time runner configuration. No need to register/deregister runners.

4. **Container Spawn** — Runs `docker run --rm` with the JIT config. The Docker socket is mounted only for repos listed in `DOCKER_SOCKET_REPOS`; every other repo runs without it.

5. **Cleanup** — Containers auto-remove on exit (`--rm`). The dispatcher tracks PIDs and logs completion status.

## API Rate Limit Management

GitHub allows 5,000 API calls/hour. The dispatcher uses an adaptive polling interval:

```
interval = max(10s, ceil(3600 × (num_repos + 2) / budget))
```

With the default budget of 1,500 and 37 repos, this gives an interval of about 94 seconds, which leaves most of the account's limit for your other tools.

## License

MIT
