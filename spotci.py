"""One tick of a private, repository-scoped GitHub Actions Spot runner pool."""
import argparse
import fcntl
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time


LABEL = "azure-spot-arm64"


def positive(number):
    return type(number) is int and number > 0


def validate(config):
    pools = config["pools"]
    if not isinstance(pools, list) or not pools or not positive(config["capacity"]):
        raise ValueError("invalid capacity")
    for key in ("repo", "profile", "resource_group", "subnet_id"):
        if len({p[key].lower() for p in pools}) != len(pools):
            raise ValueError("duplicate pool setting")
    for p in pools:
        if not all(positive(p[k]) for k in ("capacity", "ttl_minutes")):
            raise ValueError("invalid limits")
        if type(p["max_price"]) not in (float, int) or not (0 < p["max_price"] < math.inf):
            raise ValueError("invalid price cap")
        for key, pattern in {
            "repo": r"[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*",
            "workflow": r"\.github/workflows/[\w.-]+\.ya?ml",
            "branch": r"[\w][\w./-]*",
            "profile": r"[a-z][a-z0-9-]*",
            "subscription": r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
            "resource_group": r"[\w][\w.-]*",
            "location": r"[a-z0-9]+",
            "size": r"Standard_[A-Za-z0-9_]+",
            "subnet_id": r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Network/virtualNetworks/[^/]+/subnets/[^/]+",
            "image_id": r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Compute/galleries/[^/]+/images/[^/]+/versions/\d+\.\d+\.\d+",
        }.items():
            if not re.fullmatch(pattern, p[key]):
                raise ValueError("invalid pool setting")


def trusted(p, run):
    repo = p["repo"].lower()
    return (run["event"] == "push" and run["head_branch"] == p["branch"]
            and run["path"] == p["workflow"]
            and run["repository"].get("private") is True
            and run["repository"]["full_name"].lower() == repo
            and (run.get("head_repository") or {}).get("full_name", "").lower() == repo
            and run["status"] in {"queued", "in_progress"}
            and positive(run["id"]) and positive(run["run_attempt"]))


def eligible(run, job):
    labels = job["labels"]
    prefix = f"run-{run['id']}-{run['run_attempt']}-"
    return (job["status"] == "queued" and positive(job["id"])
            and job["run_id"] == run["id"] and job.get("run_attempt", run["run_attempt"]) == run["run_attempt"]
            and job["head_sha"] == run["head_sha"] and len(labels) == 2
            and LABEL in labels
            and any(re.fullmatch(prefix + r"[a-z0-9][a-z0-9-]{0,39}", x) for x in labels))


def owner(p):
    return hashlib.sha256(p["repo"].lower().encode()).hexdigest()[:12]


def name(p, job_id):
    return f"spotci-{owner(p)}-{job_id}"


def owned(p, vm):
    tags = vm.get("tags") or {}
    job = tags.get("spotciJob", "")
    return (tags.get("spotciPool") == owner(p) and re.fullmatch(r"[1-9][0-9]*", job)
            and vm["name"] == name(p, job) and tags.get("spotciExpires", "").isdigit())


def plan(config, inventory, now):
    """Each pool gets a turn. Deletions free capacity on the next fresh inventory."""
    total = sum(len(s["vms"]) for s in inventory.values())
    actions, queues = [], []
    for p in config["pools"]:
        repo = p["repo"]
        state = inventory[repo]
        existing = {v["name"] for v in state["vms"]}
        for vm in state["vms"]:
            if not owned(p, vm):
                continue
            tags = vm["tags"]
            if int(tags["spotciExpires"]) <= now or int(tags["spotciJob"]) in state["completed"]:
                actions.append(("delete", repo, vm))
        slots = max(0, p["capacity"] - len(existing))
        candidates = []
        for run, job in state["queue"]:
            if trusted(p, run) and eligible(run, job) and name(p, job["id"]) not in existing:
                existing.add(name(p, job["id"]))
                candidates.append(("create", repo, job))
        queues.append(candidates[:slots])
    while total < config["capacity"] and any(queues):
        for queue in queues:
            if queue and total < config["capacity"]:
                actions.append(queue.pop(0))
                total += 1
    return actions


class Failure(Exception):
    pass


def command(args, *, env=None, stdin="", timeout=120):
    # CLI errors and return values may contain credentials. Never echo them.
    try:
        proc = subprocess.run(args, env=env, input=stdin, text=True,
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise Failure(f"{args[0]} unavailable or timed out") from None
    if proc.returncode:
        raise Failure(f"{args[0]} exited {proc.returncode}")
    return proc.stdout


class Pool:
    def __init__(self, p, auth):
        self.p = p
        self.profile = auth / p["profile"]

    def env(self, tool):
        # No inherited GH_TOKEN, SSH agent or shared Azure CLI profile.
        root = self.profile / tool
        if not root.is_dir():
            raise Failure(f"missing {tool} profile")
        key = {"gh": "GH_CONFIG_DIR", "az": "AZURE_CONFIG_DIR"}[tool]
        return {"PATH": os.environ["PATH"], "HOME": str(self.profile), key: str(root),
                "GH_PROMPT_DISABLED": "1", "AZURE_CORE_ONLY_SHOW_ERRORS": "true"}

    def github(self, path, data=None):
        args = ["gh", "api", "--hostname", "github.com", f"repos/{self.p['repo']}/actions/{path}"]
        if data is not None:
            args.extend(["--method", "POST", "--input", "-"])
        return json.loads(command(args, env=self.env("gh"),
                                  stdin=json.dumps(data) if data is not None else ""))

    def pages(self, path, key):
        for page in range(1, 11):
            items = self.github(f"{path}&per_page=100&page={page}")[key]
            yield from items
            if len(items) < 100:
                return

    def azure(self, *args, timeout=120):
        return command(["az", "vm", *args, "--resource-group", self.p["resource_group"],
                        "--subscription", self.p["subscription"], "--output", "json"],
                       env=self.env("az"), timeout=timeout)

    def inventory(self):
        vms = json.loads(self.azure("list"))
        completed, queue = [], []
        for vm in vms:
            if owned(self.p, vm):
                job_id = int(vm["tags"]["spotciJob"])
                try:
                    if self.github(f"jobs/{job_id}")["status"] == "completed":
                        completed.append(job_id)
                except (Failure, KeyError, ValueError, TypeError):
                    pass  # Expiry still applies if the job is gone.
        try:
            for status in ("queued", "in_progress"):
                for run in self.pages(f"runs?event=push&status={status}", "workflow_runs"):
                    if trusted(self.p, run):
                        for job in self.pages(f"runs/{run['id']}/jobs?filter=latest", "jobs"):
                            queue.append((run, job))
        except (Failure, KeyError, TypeError, ValueError):
            print(f"{self.p['repo']}: queue unavailable, cleanup only", file=sys.stderr)
            return {"vms": vms, "completed": completed, "queue": [], "failed": True}
        return {"vms": vms, "completed": completed, "queue": queue}

    def delete(self, vm):
        if not owned(self.p, vm):
            raise Failure("unmanaged VM")
        self.azure("delete", "--name", vm["name"], "--yes", timeout=300)

    def create(self, job):
        p = self.p
        vm = name(p, job["id"])
        expires = int(time.time()) + 60 * p["ttl_minutes"]
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key"
            command(["ssh-keygen", "-q", "-t", "rsa", "-b", "3072", "-N", "", "-C", "spotci",
                     "-f", str(key)])
            result = json.loads(self.azure(
                "create", "--name", vm, "--location", p["location"], "--size", p["size"],
                "--image", p["image_id"], "--subnet", p["subnet_id"], "--nsg", "",
                "--public-ip-address", "", "--admin-username", "spotadmin",
                "--ssh-key-values", str(key) + ".pub", "--priority", "Spot",
                "--eviction-policy", "Delete", "--max-price", str(p["max_price"]),
                "--os-disk-delete-option", "Delete", "--nic-delete-option", "Delete",
                "--tags", f"spotciPool={owner(p)}", f"spotciJob={job['id']}",
                f"spotciExpires={expires}", timeout=600))
            try:
                self.activate(job, vm, key, result["privateIpAddress"], expires)
            except Exception:
                # The create call completed. Its fresh VM belongs to this controller.
                self.azure("delete", "--name", vm, "--yes", timeout=300)
                raise

    def activate(self, job, vm, key, address, expires):
        ip = ipaddress.IPv4Address(address)
        if not any(ip in ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            raise Failure("expected private IP")
        output = json.loads(self.azure(
            "run-command", "invoke", "--name", vm, "--command-id", "RunShellScript",
            "--scripts", "cat /etc/ssh/ssh_host_ed25519_key.pub", timeout=300))
        message = output["value"][0]["message"]
        match = re.search(r"(?m)^ssh-ed25519 ([A-Za-z0-9+/=]+)(?:\s|$)", message)
        if not match:
            raise Failure("no SSH host key")
        hosts = key.parent / "known_hosts"
        hosts.write_text(f"{ip} ssh-ed25519 {match[1]}\n")
        run = self.github(f"runs/{job['run_id']}")
        current = self.github(f"jobs/{job['id']}")
        if (not trusted(self.p, run) or not eligible(run, current)
                or current["id"] != job["id"] or current["labels"] != job["labels"]
                or time.time() >= expires):
            raise Failure("job no longer eligible")
        registration = self.github("runners/generate-jitconfig", {
            "name": f"{vm}-{secrets.token_hex(4)}", "runner_group_id": 1,
            "labels": current["labels"], "work_folder": "_work",
        })
        command(["ssh", "-F", "/dev/null", "-T", "-i", str(key), "-o", "IdentitiesOnly=yes",
                 "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                 "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"UserKnownHostsFile={hosts}",
                 f"spotadmin@{ip}", "sudo -n /usr/local/sbin/start-spot-runner"],
                stdin=registration["encoded_jit_config"] + "\n")


def sync(config, auth, apply=False, inventory=None, now=None):
    pools = {p["repo"]: Pool(p, auth) for p in config["pools"]}
    failed = False
    if inventory is None:
        inventory = {}
        for repo, pool in pools.items():
            try:
                inventory[repo] = pool.inventory()
            except (Failure, KeyError, ValueError, TypeError):
                print(f"{repo}: inventory unavailable, pausing new VMs", file=sys.stderr)
                inventory[repo] = {"vms": [], "completed": [], "queue": []}
                failed = True
        if failed:
            # Enforce the global cap even when we cannot count every pool.
            for state in inventory.values():
                state["queue"] = []
    actions = plan(config, inventory, int(time.time()) if now is None else now)
    for action, repo, item in actions:
        target = item["name"] if action == "delete" else name(pools[repo].p, item["id"])
        print("apply" if apply else "plan", action, repo, target, flush=True)
        if apply:
            try:
                getattr(pools[repo], action)(item)
            except Failure as error:
                print(f"{repo}: {error}", file=sys.stderr)
                failed = True
    return int(failed or any(state.get("failed") for state in inventory.values()))


def cost(hourly, build, boot, cleanup, jobs, retry):
    if (not positive(jobs) or not 0 <= retry < 1 or
            not all(math.isfinite(x) and x >= 0 for x in (hourly, build, boot, cleanup))):
        raise ValueError("invalid estimate inputs")
    return hourly * (build + boot + cleanup) / 60 * jobs / (1 - retry)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("demo")
    price = sub.add_parser("cost")
    for flag in ("hourly", "build-minutes", "boot-minutes", "cleanup-minutes", "retry-rate"):
        price.add_argument("--" + flag, type=float, required=True)
    price.add_argument("--jobs", type=int, required=True)
    live = sub.add_parser("sync")
    live.add_argument("config", type=Path)
    live.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.action == "cost":
        estimate = cost(args.hourly, args.build_minutes, args.boot_minutes,
                        args.cleanup_minutes, args.jobs, args.retry_rate)
        print(f"Estimated compute USD {estimate:.2f} for {args.jobs} successful jobs")
        return 0
    if args.action == "demo":
        path = Path(__file__).parent
        config = json.loads((path / "pools.example.json").read_text())
        validate(config)
        return sync(config, path, inventory=json.loads((path / "demo.json").read_text()), now=1000)
    path = args.config.resolve()
    config = json.loads(path.read_text())
    validate(config)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return sync(config, path.parent / ".auth", args.apply)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Failure as exc:
        sys.exit(str(exc))
    except (KeyError, ValueError, TypeError, OSError, IndexError, AttributeError):
        sys.exit("Check configuration, CLI access, API responses and controller lock.")
