# One GitHub Actions job per Azure Spot VM

A small Python controller watches explicitly selected workflows in multiple trusted private repositories. Each matching job gets a fresh Linux ARM64 Spot VM on a private subnet, with a repository-scoped [just-in-time GitHub runner](https://docs.github.com/en/rest/actions/self-hosted-runners#create-configuration-for-a-just-in-time-runner-for-a-repository). The controller deletes the VM after the job finishes or its lifetime expires.

This is an illustrative controller for a small, trusted installation. The offline tests use synthetic queues and simulated CLI responses. Live provisioning and eviction recovery require validation in your own sandbox. **Applying a plan can incur Azure charges and delete managed VMs.**

## Try it offline

Linux or macOS, Python 3.9+, standard library only. From this directory run

```sh
python3 spotci.py demo
python3 spotci.py cost --hourly 0.20 --build-minutes 9 --boot-minutes 1 --cleanup-minutes 1 --jobs 100 --retry-rate 0.10
python3 -m unittest discover -v
```

The demo uses [two fictional repositories](pools.example.json) and a [saved queue](demo.json). It plans three operations without calling GitHub, Azure or SSH.

```text
plan delete example/atlas spotci-cd0b7bd7cc33-9
plan create example/atlas spotci-cd0b7bd7cc33-10
plan create example/orbit spotci-34fb1095ac95-20
```

The cost example gives **$4.07 in estimated compute for 100 successful jobs**. The hourly price is illustrative. Use a real quote for your region and SKU. The model charges each attempt for boot, build and cleanup, assumes an independent retry probability, and divides by the expected success rate. It excludes controller uptime, image storage, disks, networking, logs and any GitHub charges. The calculator models retries. The controller never reruns a failed workflow.

## How one tick works

1. List VMs in every configured pool. Look for the exact controller name and ownership tags before planning any deletion. Count every VM in that resource group against capacity.
2. Read [workflow runs](https://docs.github.com/en/rest/actions/workflow-runs) and [jobs](https://docs.github.com/en/rest/actions/workflow-jobs) with the GitHub CLI. Accept queued jobs on push events only. Match repository, head repository, branch, workflow path, run ID, attempt, commit and labels.
3. Plan cleanup, then offer available slots to each repository in turn. Both the global limit and per-repository limits apply. A deletion frees space on the next poll. An existing VM name prevents a duplicate. Missing Azure inventory pauses all creates while allowing cleanup in healthy pools.
4. With `--apply`, create a [Spot VM](https://learn.microsoft.com/en-us/azure/virtual-machines/spot-vms/) using a pinned image version and a fresh SSH key. There is no public IP or assigned managed identity. The VM, OS disk and network interface use deletion policies.
5. Read the public SSH host key with [Azure Run Command](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command). Recheck the job before requesting JIT credentials. Deliver the single-use config on stdin over SSH with strict host-key pinning. No credentials go into VM tags, cloud-init, Azure command scripts or CLI arguments.
6. A systemd service consumes the config from a private file in `/run`, removes it, and launches the runner as an unprivileged account. The controller uses GitHub job completion and a VM expiry tag to reclaim the machine on a later tick.

## Opt a trusted workflow into a pool

The controller accepts only private repositories. Start with a disposable repository where every workflow author and code source is trusted. Protect the configured branch, tag namespace and workflow files. A repository runner can accept any workflow in that repository with matching labels. Labels are scheduling hints, never authorization. A malicious workflow could race a legitimate job. Keep untrusted pull requests, release credentials and production networks outside the runner's reach. See [GitHub's self-hosted runner guidance](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners).

For the example path `.github/workflows/checks.yml` use

```yaml
name: ARM smoke test
on:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  tests:
    if: github.ref == 'refs/heads/main'
    runs-on: [azure-spot-arm64, 'run-${{ github.run_id }}-${{ github.run_attempt }}-tests']
    timeout-minutes: 20
    steps:
      - run: test "$(uname -m)" = aarch64
      - run: nproc
```

Both labels are required, with no extras. Give every job a distinct suffix of 1–40 lowercase alphanumeric characters or hyphens, starting with a letter or digit. Include the matrix coordinate for a matrix job. A fresh attempt gets a different label. Use the repository's default runner group (ID 1 in the example). Ensure other runners cannot pick up these labels.

## Prepare the image and network

These commands assume **existing** infrastructure. The sample creates and deletes individual VMs. It does not configure network protections for you.

- Give each repository a dedicated, empty worker resource group and private subnet. Use different, routable RFC 1918 addresses for each pool. Attach a subnet NSG before first use. Permit inbound TCP 22 only from the controller, deny worker-to-worker and worker-to-controller initiation, and block other private networks. The [VM creation command](https://learn.microsoft.com/en-us/cli/azure/vm#az-vm-create) deliberately creates no NIC-level NSG. Azure defaults alone allow too much internal traffic.
- Provide explicit outbound connectivity such as a firewall or NAT, DNS, and the [GitHub runner endpoints](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#communication-requirements) and Azure VM agent connectivity. Keep the controller outside all worker pools.
- Choose a Spot-capable ARM64 SKU available in your region. [Standard_D8plds_v6](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dpldsv6-series) has eight cores and 16 GiB. Check quota, image compatibility and the per-hour price limit.
- Create a generalized Linux ARM64 image with systemd, Bash, OpenSSH, Azure Linux Agent, a fresh ED25519 host key generated on first boot, and your build tools. Use only the OS disk. Ensure the provisioned `spotadmin` account can run the root-owned helper with passwordless sudo. Give the job account no sudo, Docker socket, controller key, managed identity or deployment credentials.
- Install a pinned, checksum-verified [Linux ARM64 Actions runner](https://github.com/actions/runner/releases) and its system dependencies under `/opt/actions-runner`. Leave it unregistered. On the image builder, as root, install the included files and set up ownership.

```sh
useradd --system --user-group --create-home --shell /bin/bash spotrunner
chown -R spotrunner:spotrunner /opt/actions-runner
install -o root -g root -m 0755 image/start-spot-runner /usr/local/sbin/start-spot-runner
install -o root -g root -m 0644 image/spot-runner.service /etc/systemd/system/spot-runner.service
systemctl daemon-reload
```

Leave the service disabled at boot. The controller starts it after admission. The helper uses the runner's [environment input handling](https://github.com/actions/runner/blob/main/src/Runner.Listener/CommandSettings.cs) for `ACTIONS_RUNNER_INPUT_JITCONFIG`. Test this behavior on the exact runner version baked into the image. A job owns its VM and can access local runner state. Always destroy the VM after one job. Forward sanitized diagnostics outside the VM before enabling unattended use. Refresh the image regularly.

## Configure a single controller

Install Python, `gh`, `az`, OpenSSH client and `ssh-keygen` on a trusted Linux machine with private routes to each subnet. Use a protected configuration directory outside source control. Begin with one pool and both capacity values set to 1.

```sh
umask 077
mkdir -p "$HOME/spot-config/.auth/atlas/gh" "$HOME/spot-config/.auth/atlas/az"
cp pools.example.json "$HOME/spot-config/pools.json"
```

Replace every placeholder, remove unused pools and set an explicit positive hourly USD maximum. Use full Azure resource IDs and an immutable Compute Gallery image version. Each pool needs a unique local profile, repository, resource group and subnet. The TTL starts before provisioning. Allow time for startup, queue assignment and the workflow timeout.

The controller reads profiles relative to the file, for example `.auth/atlas/gh` and `.auth/atlas/az`. For each profile, provision credentials out of band using your secrets manager or CLI login flows. Do not include credentials in JSON or commit these directories.

| Tool | Environment when preparing the profile | Scope |
|---|---|---|
| GitHub CLI | `GH_CONFIG_DIR=$HOME/spot-config/.auth/atlas/gh` | Dedicated repository credentials with Actions read and Administration write for the repository JIT endpoint. GitHub.com only. |
| Azure CLI | `AZURE_CONFIG_DIR=$HOME/spot-config/.auth/atlas/az` | Per-pool service principal with worker VM, disk, NIC, resource deployment and Run Command permissions only in the dedicated group, plus image read and subnet read/join on the specified resources. |

Use separate accounts and isolated credential storage. Verify the effective account for each CLI, including any OS credential helper. The controller supplies only its per-tool profile, home, executable path and noninteractive settings. It drops ambient tokens. Arrange renewal and alert on auth failures. Apply a budget and strict quota independently of the script.

```sh
# Live inventory, read-only
python3 spotci.py sync "$HOME/spot-config/pools.json"

# Provision and clean up. Costs money.
python3 spotci.py sync "$HOME/spot-config/pools.json" --apply
```

Each invocation runs once. Schedule the second command on a single controller, for example with a systemd timer one minute after each invocation finishes. The local file lock protects one configuration path. It does not coordinate distributed controllers. Creates run sequentially. A long provisioning call delays cleanup. Keep running the controller until its VMs have been reclaimed.

## Operational limits

- Azure can evict a [Spot VM](https://learn.microsoft.com/en-us/azure/virtual-machines/spot-vms/) at short notice. If a job remains queued after eviction, the next tick can replace the missing VM. A running job may fail. Rerun it explicitly or use a separate reliable pool for work that cannot be interrupted.
- The TTL is enforced at reconciliation time, including during a GitHub outage. An offline controller cannot clean up. Configure an independent expiry monitor, detect orphan disks and NICs after partial provisioning, and alert on stale runner registrations. Clean up before removing or renaming a pool. No automatic spending limit bounds repeated creation for a permanently queued job.
- One scan reads up to 1,000 items per filtered GitHub list. Watch API limits and queue age. The scheduler is intentionally small. Test denied permissions, capacity exhaustion, interrupted startup, expiry and cleanup with a low-budget sandbox before expanding.
- Compare billed cost per completed job and elapsed time from queue entry to completion, including retries. The offline calculator does not measure either one.
