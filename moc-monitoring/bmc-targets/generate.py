#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml"]
# ///
"""Generate the Prometheus targets for every BMC moc-monitoring watches.

The hosts in our clusters come from the oac-infra Ansible inventory. It is read
with ansible-inventory, so group vars resolve the same way they do for Ansible.
Everything else (ESI nodes, spares, Dell FX2 CMCs and Lenovo enclosure SMMs)
comes from unassigned.yaml next to this script. The result is written to
../base/prometheus/files/bmc_targets.yaml.

unassigned.yaml is updated too: BMCs that joined the inventory are taken out, and
BMCs that left it since the last run (they were in a cluster in the existing
bmc_targets.yaml) are put in, so they don't drop out of monitoring. To stop
monitoring a BMC, delete it from unassigned.yaml.

Every target gets these labels, and through them so does every series scraped
from it:

  cluster    the inventory's `cluster` var; failing that, the host's inventory
             group (e.g. ark-cohort), or "standalone" if it has none.
             "unassigned" for everything from unassigned.yaml.
  role       control, compute, gpu or bastion, taken from the inventory
             hostname; "other" if the hostname has none of them.
  node       inventory hostname, e.g. oac-prod-infra-control-0
  node_name  rack location name, e.g. MOC-R4PAC10U33-S1A
  bmc_type   idrac, lenovo, smm or cmc

Usage:
  ./generate.py [--oac-infra PATH]

PATH is an oac-infra checkout and defaults to oac-infra next to this repo.
ansible-inventory must be on PATH.
"""

import argparse
import ipaddress
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
OUTPUT = HERE.parent / "base" / "prometheus" / "files" / "bmc_targets.yaml"
UNASSIGNED = HERE / "unassigned.yaml"
DEFAULT_OAC_INFRA = HERE.parents[2] / "oac-infra"

BMC_TYPES = ("idrac", "lenovo", "smm", "cmc")
UNASSIGNED_BMC_RE = re.compile(r"\s+- (\d+\.\d+\.\d+\.\d+)\b")
ROLE_RE = re.compile(r"(?:^|-)(control|compute|gpu|bastion)(?=-|\d|$)")
# Groups that don't say anything about which cluster a host is in.
IGNORED_GROUPS = {"all", "ungrouped", "_bmcs", "bmc_idrac", "bmc_lenovo"}


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def read_inventory(oac_infra):
    infra = oac_infra / "infra"
    # Run from infra/ so its ansible.cfg (inventory plugins) applies.
    result = subprocess.run(
        ["ansible-inventory", "--list"],
        cwd=infra,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def leaf_groups(inventory):
    """Map each host to the groups that list it directly."""
    groups = {}
    for group, data in inventory.items():
        if group == "_meta" or group in IGNORED_GROUPS:
            continue
        for host in data.get("hosts", []):
            groups.setdefault(host, []).append(group)
    return groups


def cluster_targets(inventory):
    hostvars = inventory["_meta"]["hostvars"]
    groups = leaf_groups(inventory)
    targets = []
    for host, hv in hostvars.items():
        if "bmc_addr" not in hv:
            continue
        if hv.get("bmc_type") not in ("idrac", "lenovo"):
            sys.exit(f"{host}: unknown bmc_type {hv.get('bmc_type')!r}")

        cluster = hv.get("cluster")
        if not cluster:
            host_groups = groups.get(host, [])
            if len(host_groups) > 1:
                sys.exit(f"{host}: no cluster var and several groups {host_groups}")
            cluster = host_groups[0].replace("_", "-") if host_groups else "standalone"

        role = ROLE_RE.search(host)
        targets.append(
            {
                "addr": hv["bmc_addr"],
                "labels": {
                    "cluster": cluster,
                    "role": role.group(1) if role else "other",
                    "node": host,
                    "node_name": hv.get("node_name", ""),
                    "bmc_type": hv["bmc_type"],
                },
            }
        )

    seen = {}
    for t in targets:
        other = seen.setdefault(t["addr"], t["labels"]["node"])
        if other != t["labels"]["node"]:
            sys.exit(f"{t['addr']} is the BMC of both {other} and {t['labels']['node']}")

    return sorted(targets, key=lambda t: (t["labels"]["cluster"], t["labels"]["node"]))


def update_unassigned(in_clusters):
    """Move BMCs in and out of unassigned.yaml to match the inventory.

    Edits lines rather than dumping YAML, to keep the file's comments.
    """
    lines = []
    listed = set()
    for line in UNASSIGNED.read_text().splitlines():
        match = UNASSIGNED_BMC_RE.match(line)
        if match and match[1] in in_clusters:
            print(f"{match[1]} is {in_clusters[match[1]]} now, removed from {UNASSIGNED.name}")
            continue
        if match:
            listed.add(match[1])
        lines.append(line)

    previous = yaml.safe_load(OUTPUT.read_text()) if OUTPUT.exists() else []
    for entry in previous:
        labels = entry["labels"]
        if labels["cluster"] == "unassigned":
            continue
        for addr in entry["targets"]:
            if addr in in_clusters or addr in listed:
                continue
            insert_bmc(lines, labels["bmc_type"], addr)
            print(
                f"{addr} was {labels['node']} ({labels['cluster']}) and left oac-infra, "
                f"added to {UNASSIGNED.name}"
            )

    UNASSIGNED.write_text("\n".join(lines) + "\n")


def insert_bmc(lines, bmc_type, addr):
    """Insert addr into its bmc_type section, in address order."""
    if f"{bmc_type}:" not in lines:
        sys.exit(f"{UNASSIGNED.name}: no {bmc_type} section to add {addr} to")
    position = lines.index(f"{bmc_type}:") + 1
    for i in range(position, len(lines)):
        if re.match(r"\w", lines[i]):
            break
        match = UNASSIGNED_BMC_RE.match(lines[i])
        if match and ipaddress.ip_address(match[1]) < ipaddress.ip_address(addr):
            position = i + 1
    lines.insert(position, f"  - {addr}")


def unassigned_targets():
    with open(UNASSIGNED) as f:
        unassigned = yaml.safe_load(f)

    unknown = set(unassigned) - set(BMC_TYPES)
    if unknown:
        sys.exit(f"{UNASSIGNED.name}: unknown BMC types {sorted(unknown)}")

    entries = []
    for bmc_type in BMC_TYPES:
        addrs = unassigned.get(bmc_type) or []
        if addrs:
            entries.append(
                {
                    "targets": sorted(set(addrs), key=ipaddress.ip_address),
                    "labels": {
                        "cluster": "unassigned",
                        "role": "chassis" if bmc_type in ("cmc", "smm") else "unassigned",
                        "bmc_type": bmc_type,
                    },
                }
            )
    return entries


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--oac-infra", type=Path, default=DEFAULT_OAC_INFRA)
    args = parser.parse_args()

    oac_infra = args.oac_infra.resolve()
    commit = git(oac_infra, "describe", "--always", "--dirty")
    behind = git(oac_infra, "rev-list", "--count", "HEAD..origin/main")
    if behind != "0":
        print(
            f"warning: {oac_infra} is {behind} commits behind origin/main "
            "(as of its last fetch)",
            file=sys.stderr,
        )

    clusters = cluster_targets(read_inventory(oac_infra))
    in_clusters = {t["addr"]: f"{t['labels']['node']} ({t['labels']['cluster']})" for t in clusters}
    entries = [{"targets": [t["addr"]], "labels": t["labels"]} for t in clusters]
    update_unassigned(in_clusters)
    entries += unassigned_targets()

    header = (
        f"# Generated by moc-monitoring/bmc-targets/generate.py from oac-infra {commit}\n"
        "# and bmc-targets/unassigned.yaml. Don't edit it by hand: change those and\n"
        "# re-run the script.\n"
    )
    OUTPUT.write_text(header + yaml.safe_dump(entries, sort_keys=False, width=200))

    n_unassigned = sum(len(e["targets"]) for e in entries[len(clusters):])
    print(
        f"wrote {OUTPUT.relative_to(HERE.parents[1])}: {len(clusters)} cluster BMCs "
        f"in {len({t['labels']['cluster'] for t in clusters})} groups, "
        f"{n_unassigned} unassigned"
    )


if __name__ == "__main__":
    main()
