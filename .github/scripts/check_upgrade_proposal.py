import json
import os
import re
import sys
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

RPCS = {
    "mainnet": "https://cosmos-rpc.xrplevm.org",
    "testnet": "https://cosmos-rpc.testnet.xrplevm.org",
    "devnet": "https://cosmos-rpc.devnet.xrplevm.org",
}
UPGRADE_TYPE = "/cosmos.upgrade.v1beta1.MsgSoftwareUpgrade"
SAMPLE_BLOCKS = 5000


def fetch_json(url, gh=False):
    headers = {"User-Agent": "xrplevm-governance-check"}
    if gh:
        headers["Accept"] = "application/vnd.github+json"
        if token := os.environ.get("GITHUB_TOKEN"):
            headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=15) as res:
        return json.loads(res.read())


def parse_time(ts):
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", ts).replace("Z", "+00:00"))


def fmt_duration(sec):
    mins = max(0, round(sec / 60))
    days, rem = divmod(mins, 1440)
    hours, mins = divmod(rem, 60)
    return " ".join(p for p in (f"{days}d" * bool(days), f"{hours}h" * bool(days or hours), f"{mins}m") if p)


@lru_cache(maxsize=None)
def get_release(owner, repo, tag):
    try:
        data = fetch_json(f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}", gh=True)
    except HTTPError as e:
        return None if e.code == 404 else f"GitHub API HTTP {e.code}"
    except Exception as e:
        return str(e)

    assets = {a["name"]: (a.get("digest") or "").lower() for a in data.get("assets", [])}
    if any(k != "checksums.txt" and not v for k, v in assets.items()):
        txt_url = next((a["browser_download_url"] for a in data.get("assets", []) if a["name"] == "checksums.txt"), None)
        if txt_url:
            with urlopen(txt_url, timeout=15) as res:
                for line in res.read().decode().splitlines():
                    if m := re.match(r"^([a-fA-F0-9]{64})\s+\*?(.+)$", line.strip()):
                        if not assets.get(m.group(2)):
                            assets[m.group(2)] = f"sha256:{m.group(1).lower()}"
    return assets


def check_height(network, target):
    rpc = RPCS.get(network)
    if not rpc or target <= 0:
        return [f"- :warning: Skipped height check (`network={network}`, `height={target}`)."], False
    try:
        sync = fetch_json(f"{rpc}/status")["result"]["sync_info"]
        latest, latest_t = int(sync["latest_block_height"]), parse_time(sync["latest_block_time"])
        if target <= latest:
            return [
                f"- Target height: `{target:,}` | Current: `{latest:,}` ({latest_t:%Y-%m-%d %H:%M} UTC)",
                f"- :x: **Target height is in the past** ({latest - target:,} blocks ago)",
            ], True

        sample = max(max(1, int(sync["earliest_block_height"])), latest - SAMPLE_BLOCKS)
        sample_t = parse_time(fetch_json(f"{rpc}/block?height={sample}")["result"]["block"]["header"]["time"])
        avg_sec = (latest_t - sample_t).total_seconds() / (latest - sample)
        rem_sec = (target - latest) * avg_sec
        eta = latest_t + timedelta(seconds=rem_sec)
        return [
            f"- Target height: `{target:,}` | Current: `{latest:,}` ({latest_t:%Y-%m-%d %H:%M} UTC)",
            f"- Estimated time: **{eta:%Y-%m-%d %H:%M} UTC** (~{fmt_duration(rem_sec)} remaining, {avg_sec:.2f}s/block)",
        ], False
    except Exception as e:
        return [f"- :warning: RPC check failed ({rpc}): {e}"], False


def check_binaries(raw_info):
    try:
        binaries = (json.loads(raw_info) if isinstance(raw_info, str) else raw_info or {}).get("binaries") or {}
    except Exception as e:
        return [f":warning: Could not parse `plan.info`: {e}"], False
    if not binaries:
        return [":warning: No `binaries` declared in `plan.info`."], False

    rows, suggested, failed = [], {}, False
    for platform, raw_url in binaries.items():
        url = urlparse(raw_url)
        given = (parse_qs(url.query).get("checksum") or [None])[0]
        m = re.match(r"^/([^/]+)/([^/]+)/releases/download/([^/]+)/(.+)$", url.path) if url.hostname == "github.com" else None
        if not m:
            rows.append(f"| `{platform}` | `{Path(url.path).name or raw_url}` | {'Present' if given else 'Missing'} | :warning: Non-GitHub URL (not verified) |")
            suggested[platform] = raw_url
            continue

        owner, repo, tag, asset = (unquote(x) for x in m.groups())
        release = get_release(owner, repo, tag)
        if release is None:
            note = f"Release `{tag}` not found (404 / private)" + ("; checksum not verified" if given else " and no checksum")
            status = f":warning: {note}"
        elif isinstance(release, str):
            status = f":warning: Could not query release `{tag}` ({release})"
        elif asset not in release:
            status = f":warning: Asset not found in release `{tag}` (404)"
        elif not given:
            status = ":warning: No checksum in URL (confirm intentional)"
            if release[asset]:
                suggested[platform] = f"{raw_url}{'&' if '?' in raw_url else '?'}checksum={release[asset]}"
        elif not release[asset]:
            status = f":warning: Release `{tag}` has no checksum metadata"
        elif not given.lower().startswith("sha256:"):
            status = ":warning: Only `sha256:` checksums can be verified"
        elif given.lower() == release[asset]:
            status = ":white_check_mark: Checksum matches release"
        else:
            status = f":x: **Checksum mismatch** (release: `{release[asset][:19]}...`)"
            failed = True

        suggested.setdefault(platform, raw_url)
        short = f"`{given[:19]}...`" if given and len(given) > 22 else (f"`{given}`" if given else "Missing")
        rows.append(f"| `{platform}` | `{asset}` | {short} | {status} |")

    lines = ["| Platform | Asset | Checksum | Status |", "| --- | --- | --- | --- |", *rows]
    if any(suggested[k] != binaries[k] for k in binaries):
        snippet = json.dumps({"binaries": suggested}, indent=2)
        lines += ["", "<details><summary>Copy-paste <code>binaries</code> with checksums</summary>", "", "```json", snippet, "```", "</details>"]
    return lines, failed


def main():
    args = sys.argv[1:]
    out_path = Path(args[1]) if len(args) >= 2 and args[0] == "--out" else None
    files = args[2:] if out_path else args

    sections, failed = [], False
    for f in files:
        norm = f.removeprefix("./").replace("\\", "/")
        net_match = re.search(r"(?:^|/)proposals/(mainnet|testnet|devnet)/[^/]+/proposal\.json$", norm)
        network = net_match.group(1) if net_match else None
        msgs = [m for m in json.loads(Path(f).read_text()).get("messages", []) if m.get("@type") == UPGRADE_TYPE]
        for msg in msgs:
            plan = msg.get("plan") or {}
            h_lines, h_fail = check_height(network, int(plan.get("height") or 0))
            b_lines, b_fail = check_binaries(plan.get("info"))
            failed |= h_fail or b_fail
            sections.append("\n".join([
                f"#### `{norm}` (`{plan.get('name', 'unnamed')}`)",
                "",
                f"**Block height (`{network or 'unknown'}`)**",
                *h_lines,
                "",
                "**Binaries & checksums**",
                "",
                *b_lines,
                "",
            ]))

    if not sections:
        return

    report = "\n".join(["### Upgrade Proposal Check", "", *sections])
    if out_path:
        out_path.write_text(report)
    else:
        print(report)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
