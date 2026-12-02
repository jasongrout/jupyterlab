"""Summarize GitHub Actions timings of recent pull request CI runs.

Usage: python ci_timings.py [--repo owner/repo] [-n commits] [--since YYYY-MM-DD] > timings.txt
Needs an authenticated `gh` CLI. Makes roughly 15 API calls per commit.
Only runs created on or after --since are sampled, so that older CI setups do not skew the numbers.
"""

import argparse
import json
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime

parser = argparse.ArgumentParser()
parser.add_argument("--repo", default="jupyterlab/jupyterlab")
parser.add_argument("-n", type=int, default=15, help="number of pull request commits to sample")
# After skipLibCheck (2026-11-26), the Linux JS build change and the maintainer-tools bump (2026-11-30)
parser.add_argument("--since", default="2026-12-01", help="only use runs created on or after this date")
ARGS = parser.parse_args()
REPO = ARGS.repo
N_SHAS = ARGS.n
# A commit is sampled only when these workflows ran to completion for it
KEY_WORKFLOWS = {"UI Tests", "Linux Tests", "Linux JS Tests"}
# Per-minute multipliers GitHub uses for private-repository billing
OS_MULT = {"linux": 1, "windows": 2, "macos": 10}


def api(path, tries=5):
    """Call the GitHub API, retrying the intermittent 5xx errors of the jobs endpoint."""
    for attempt in range(tries):
        out = subprocess.run(["gh", "api", path], capture_output=True, text=True)
        if out.returncode == 0:
            return json.loads(out.stdout)
        log(f"retry {attempt + 1}/{tries} {path}: {out.stderr.strip()[:200]}")
        time.sleep(2 ** attempt)
    raise RuntimeError(f"gh api {path} failed: {out.stderr.strip()}")


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def secs(a, b):
    return (ts(b) - ts(a)).total_seconds()


def med(xs):
    return statistics.median(xs) if xs else 0.0


def p90(xs):
    return sorted(xs)[max(0, -(-9 * len(xs) // 10) - 1)] if xs else 0.0


def runner_os(job):
    labels = " ".join(job.get("labels") or []).lower() + " " + (job.get("runner_name") or "").lower()
    if "macos" in labels:
        return "macos"
    if "windows" in labels:
        return "windows"
    return "linux"


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# 1. Pull request runs, grouped by head commit
runs = []
for page in range(1, 6):
    data = api(f"repos/{REPO}/actions/runs?event=pull_request&created=>={ARGS.since}&per_page=100&page={page}")
    runs.extend(data["workflow_runs"])
    if len(data["workflow_runs"]) < 100:
        break
log(f"{len(runs)} pull_request runs listed")

by_sha = defaultdict(list)
for r in runs:
    by_sha[r["head_sha"]].append(r)


def complete(rs):
    done = {r["name"] for r in rs if r["status"] == "completed" and r["conclusion"] in ("success", "failure") and r["run_attempt"] == 1}
    return KEY_WORKFLOWS <= done


shas = [s for s, rs in sorted(by_sha.items(), key=lambda kv: max(r["created_at"] for r in kv[1]), reverse=True) if complete(rs)][:N_SHAS]
log(f"{len(shas)} commits sampled")

# 2. Superseded runs: runs still going when a newer commit on the same branch started CI
branch_shas = defaultdict(dict)
for r in runs:
    key = ((r.get("head_repository") or {}).get("full_name"), r["head_branch"])
    t = branch_shas[key].get(r["head_sha"])
    branch_shas[key][r["head_sha"]] = min(t, r["created_at"]) if t else r["created_at"]
superseded = defaultdict(lambda: [0, 0.0, 0])  # workflow -> [count, wall-minutes after superseded, cancelled count]
for r in runs:
    if r["status"] != "completed" or r["name"] == "All Green":
        continue
    key = ((r.get("head_repository") or {}).get("full_name"), r["head_branch"])
    newer = [t for s, t in branch_shas[key].items() if t > r["created_at"] and s != r["head_sha"]]
    if newer and min(newer) < r["updated_at"]:
        superseded[r["name"]][0] += 1
        superseded[r["name"]][1] += secs(min(newer), r["updated_at"]) / 60
        superseded[r["name"]][2] += r["conclusion"] == "cancelled"

# 3. Jobs of the sampled commits
job_stats = defaultdict(lambda: {"dur": [], "queue": [], "os": "linux", "wf": ""})
step_stats = defaultdict(list)  # (step name) -> per-commit total seconds
wf_stats = defaultdict(lambda: {"wall": [], "jobmin": [], "billmin": []})
latency = []
os_minutes = defaultdict(list)
for i, sha in enumerate(shas):
    log(f"commit {i + 1}/{len(shas)} {sha[:8]}")
    rs = [r for r in by_sha[sha] if r["run_attempt"] == 1 and r["status"] == "completed"]
    start = min(r["created_at"] for r in rs)
    ends = [(r["updated_at"], r["name"]) for r in rs if r["name"] != "All Green" and r["conclusion"] != "skipped"]
    end, last = max(ends)
    latency.append((secs(start, end) / 60, last, sha[:8]))
    per_step = defaultdict(float)
    per_os = defaultdict(float)
    for r in rs:
        jobs = []
        page = 1
        while True:
            try:
                d = api(f"repos/{REPO}/actions/runs/{r['id']}/jobs?per_page=100&page={page}")
            except RuntimeError as e:
                log(f"skipping run {r['id']} ({r['name']}): {e}")
                break
            jobs.extend(d["jobs"])
            if len(d["jobs"]) < 100:
                break
            page += 1
        jobmin = billmin = 0.0
        for j in jobs:
            if not j.get("started_at") or not j.get("completed_at") or j["conclusion"] == "skipped":
                continue
            dur = secs(j["started_at"], j["completed_at"])
            if dur <= 0:
                continue
            os_ = runner_os(j)
            st = job_stats[(r["name"], j["name"])]
            st["dur"].append(dur)
            st["queue"].append(max(0.0, secs(j["created_at"], j["started_at"])))
            st["os"] = os_
            jobmin += dur / 60
            billmin += -(-dur // 60) * OS_MULT[os_]
            per_os[os_] += dur / 60
            for s in j.get("steps") or []:
                if s.get("started_at") and s.get("completed_at"):
                    name = s["name"]
                    # Steps named after the matrix group are the same step
                    for prefix in ("Run test ", "Restore ", "Upload "):
                        if name.startswith(prefix):
                            name = prefix + "<group>"
                    per_step[(r["name"], name)] += secs(s["started_at"], s["completed_at"])
        if jobmin:
            wf_stats[r["name"]]["wall"].append(secs(r["run_started_at"], r["updated_at"]) / 60)
            wf_stats[r["name"]]["jobmin"].append(jobmin)
            wf_stats[r["name"]]["billmin"].append(billmin)
    for k, v in per_step.items():
        step_stats[k].append(v)
    for k, v in per_os.items():
        os_minutes[k].append(v)

# 4. Report
n = len(shas)
print(f"# {REPO}: {n} pull request commits, runs from {min(r['created_at'] for r in runs)} to {max(r['created_at'] for r in runs)}\n")

print("## Latency from first run created to last run finished (excluding All Green)")
lat = [x[0] for x in latency]
print(f"median {med(lat):.1f} min, p90 {p90(lat):.1f} min")
last_counts = defaultdict(int)
for _, wf, _ in latency:
    last_counts[wf] += 1
print("finished last: " + ", ".join(f"{k} x{v}" for k, v in sorted(last_counts.items(), key=lambda kv: -kv[1])))
print("per commit: " + ", ".join(f"{s}={m:.0f}" for m, _, s in latency))

print("\n## Job minutes per commit by OS (median)")
for k, v in os_minutes.items():
    v = v + [0.0] * (n - len(v))
    print(f"{k:8s} {med(v):7.1f}")

print("\n## Workflows (median per commit): wall min, job min, billable-equivalent min (rounded per job, OS multiplier)")
for wf, d in sorted(wf_stats.items(), key=lambda kv: -med(kv[1]["jobmin"])):
    print(f"{wf[:45]:45s} n={len(d['wall']):2d} wall={med(d['wall']):6.1f} jobmin={med(d['jobmin']):6.1f} bill={med(d['billmin']):6.1f}")

print("\n## Jobs (median dur min, p90 dur, median queue min, p90 queue, count)")
for (wf, name), d in sorted(job_stats.items(), key=lambda kv: (kv[0][0], -med(kv[1]["dur"]))):
    print(f"{wf[:20]:20s} {name[:62]:62s} {d['os'][:3]} dur={med(d['dur'])/60:5.1f}/{p90(d['dur'])/60:5.1f} q={med(d['queue'])/60:5.1f}/{p90(d['queue'])/60:5.1f} n={len(d['dur'])}")

print("\n## Steps summed over all jobs of a workflow (median seconds per commit, top 50)")
rows = sorted(step_stats.items(), key=lambda kv: -med(kv[1] + [0.0] * (n - len(kv[1]))))[:50]
for (wf, step), v in rows:
    v = v + [0.0] * (n - len(v))
    print(f"{med(v):7.0f}s  {wf[:22]:22s} {step[:70]}")

print("\n## Runs still going after a newer commit on the same branch started CI (all listed runs)")
for wf, (c, mins, canc) in sorted(superseded.items(), key=lambda kv: -kv[1][1]):
    print(f"{wf[:45]:45s} runs={c:3d} cancelled={canc:3d} wall-min after superseded={mins:7.1f}")
