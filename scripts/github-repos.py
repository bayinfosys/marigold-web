"""List Marigold registries published on GitHub.

Searches GitHub for public, non-archived repositories carrying a topic
(any owner). For each one, takes the latest release (the highest vX.Y.Z
tag; pushing a v* tag is what publishes a registry), reads
marigold-registry.toml at that tag, and finds the applications the way
`marigold registry build` does: <root>/<name>/marigold.toml, one level
below the root, hidden directories excluded. A marigold.toml at any
other depth fails the build, so it makes the repository an error here.
An application's version is the registry tag.
Writes _data/github-repos.json for the Jekyll listing page.

  python scripts/github-repos.py
  python scripts/github-repos.py --topic marigold-registry --out _data/github-repos.json

Each repository gets a status:
  ok           released, marigold-registry.toml found at the tag
  unreleased   no vX.Y.Z tag
  no-registry  no marigold-registry.toml at the tag
  error        git or TOML failure (see "error")

Needs git on PATH. Set GITHUB_TOKEN to raise the API rate limit
(optional; in Actions use the workflow token). Standard library only;
Python 3.11 or later. If the search fails the script exits non-zero and
leaves the existing output file untouched.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
DEFAULT_TOPICS = ["marigold-registry"]
REGISTRY_FILE = "marigold-registry.toml"
APPLICATION_FILE = "marigold.toml"
PER_PAGE = 100
MAX_RESULTS = 1000  # hard limit of the search API
MAX_TOML_BYTES = 64 * 1024
TIMEOUT = 30
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")  # stable releases only


def warn(msg):
    print(f"warning: {msg}", file=sys.stderr)


# -- HTTP ------------------------------------------------------------------

def request(url, token=None, accept="application/vnd.github+json", limit=None):
    headers = {
        "Accept": accept,
        "User-Agent": "marigold-web-github-repos",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read() if limit is None else resp.read(limit)


def search(topic, token):
    """Yield every repository item for the topic, following pages."""
    query = f"topic:{topic} archived:false is:public"
    page, seen = 1, 0
    while seen < MAX_RESULTS:
        params = urllib.parse.urlencode({"q": query, "per_page": PER_PAGE, "page": page})
        data = json.loads(request(f"{API}/search/repositories?{params}", token))
        if data.get("incomplete_results"):
            warn(f"search for topic:{topic} reported incomplete results")
        items = data.get("items", [])
        yield from items
        seen += len(items)
        if len(items) < PER_PAGE or seen >= data.get("total_count", 0):
            return
        page += 1


def fetch_toml(full_name, ref, path):
    """Return (raw text, parsed dict) for a file at ref; raises ValueError."""
    parts = full_name.split("/") + [ref] + path.split("/")
    url = f"{RAW}/" + "/".join(urllib.parse.quote(p) for p in parts)
    try:
        body = request(url, accept="text/plain", limit=MAX_TOML_BYTES + 1)
    except urllib.error.URLError as e:
        raise ValueError(f"{path}: {e}") from None
    if len(body) > MAX_TOML_BYTES:
        raise ValueError(f"{path}: larger than {MAX_TOML_BYTES} bytes")
    try:
        text = body.decode("utf-8")
        return text, tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"{path}: {e}") from None


def github_release(full_name, tag, token):
    """The GitHub Release for a tag, or None if the tag has no Release.

    Signature handling is to be decided; assets are listed so a signature
    file attached to the Release is visible in the data.
    """
    url = f"{API}/repos/{full_name}/releases/tags/{urllib.parse.quote(tag)}"
    try:
        rel = json.loads(request(url, token))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            warn(f"{full_name}: release {tag}: HTTP {e.code}")
        return None
    except urllib.error.URLError as e:
        warn(f"{full_name}: release {tag}: {e.reason}")
        return None
    return {
        "name": rel.get("name") or tag,
        "html_url": rel.get("html_url"),
        "published_at": rel.get("published_at"),
        "prerelease": rel.get("prerelease", False),
        "assets": [
            {"name": a["name"], "size": a["size"], "url": a["browser_download_url"]}
            for a in rel.get("assets", [])
        ],
    }


# -- git -------------------------------------------------------------------

def git(*args, cwd=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True,
        capture_output=True, text=True, timeout=120,
    ).stdout


def latest_tag(clone_url):
    """(tag, commit) of the highest vX.Y.Z tag, or (None, None)."""
    out = git("ls-remote", "--tags", "--refs", clone_url, "refs/tags/v*")
    best = None
    for line in out.splitlines():
        sha, ref = line.split("\t")
        tag = ref.removeprefix("refs/tags/")
        m = TAG_RE.match(tag)
        if m:
            key = tuple(int(n) for n in m.groups())
            if best is None or key > best[0]:
                best = (key, tag, sha)
    return (best[1], best[2]) if best else (None, None)


def tree_paths(clone_url, tag):
    """File paths at a tag. Fetches trees only, no file contents."""
    with tempfile.TemporaryDirectory() as tmp:
        git("init", "-q", cwd=tmp)
        git("fetch", "-q", "--depth", "1", "--filter=blob:none",
            clone_url, f"refs/tags/{tag}", cwd=tmp)
        return git("ls-tree", "-r", "--name-only", "-z", "FETCH_HEAD", cwd=tmp).split("\0")


def application_paths(paths):
    """Application directories, as `marigold registry build` finds them.

    Applications sit one level below the root: <root>/<name>/marigold.toml.
    Hidden directories are skipped. A marigold.toml deeper than that is an
    error (the build rejects it); one at the root is the registry's own
    business and is ignored, as the build does.
    """
    found = []
    for p in paths:
        parts = p.split("/")
        if parts[-1] != APPLICATION_FILE or len(parts) < 2:
            continue
        if any(d.startswith(".") for d in parts[:-1]):
            continue
        if len(parts) > 2:
            raise ValueError(
                f"{p}: applications sit one level below the registry root, "
                f"as <root>/<name>/{APPLICATION_FILE}"
            )
        found.append(parts[0])
    return sorted(found)


# -- assembly --------------------------------------------------------------

def application(full_name, tag, html_url, path):
    app = {
        "path": path,
        "html_url": f"{html_url}/tree/{tag}/{path}",
        "name": path,
        "description": "",
        "manifest": None,
        "error": None,
    }
    try:
        _, manifest = fetch_toml(full_name, tag, f"{path}/{APPLICATION_FILE}")
    except ValueError as e:
        app["error"] = str(e)
        warn(f"{full_name}@{tag}: {e}")
        return app
    section = manifest.get("application") or {}
    app.update(
        name=section.get("name") or app["name"],
        description=section.get("description") or "",
        manifest=manifest,
    )
    return app


def entry(item, token):
    full_name = item["full_name"]
    licence = item.get("license") or {}
    repo = {
        "full_name": full_name,
        "owner": item["owner"]["login"],
        "name": item["name"],
        "description": item.get("description") or "",
        "html_url": item["html_url"],
        "homepage": item.get("homepage") or "",
        "topics": sorted(item.get("topics") or []),
        "stars": item.get("stargazers_count", 0),
        "licence": licence.get("spdx_id") or "",
        "status": "ok",
        "error": None,
        "version": "",
        "release": None,
        "registry_toml": None,
        "registry": None,
        "applications": [],
    }
    try:
        tag, commit = latest_tag(item["clone_url"])
        if tag is None:
            repo["status"] = "unreleased"
            return repo
        repo["version"] = tag.removeprefix("v")
        repo["release"] = {
            "tag": tag,
            "commit": commit,
            "html_url": f"{item['html_url']}/tree/{tag}",
            "github_release": github_release(full_name, tag, token),
            "signature": None,  # to be decided
        }
        paths = tree_paths(item["clone_url"], tag)
        if REGISTRY_FILE not in paths:
            repo["status"] = "no-registry"
            return repo
        repo["registry_toml"], parsed = fetch_toml(full_name, tag, REGISTRY_FILE)
        repo["registry"] = parsed.get("registry") or {}
        repo["applications"] = [
            application(full_name, tag, item["html_url"], p)
            for p in application_paths(paths)
        ]
    except (subprocess.SubprocessError, ValueError) as e:
        detail = getattr(e, "stderr", None) or str(e)
        repo["status"], repo["error"] = "error", detail.strip()
        warn(f"{full_name}: {repo['error']}")
    return repo


def write_atomic(path, payload):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        # default=str covers TOML dates and times
        json.dump(payload, f, indent=2, ensure_ascii=True, default=str)
        f.write("\n")
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--topic", action="append",
                    help=f"repeatable; default {' and '.join(DEFAULT_TOPICS)}")
    ap.add_argument("--out", default="_data/github-repos.json")
    args = ap.parse_args()
    topics = args.topic or DEFAULT_TOPICS

    token = os.environ.get("GITHUB_TOKEN") or None
    items = {}
    try:
        for topic in topics:
            for item in search(topic, token):
                items[item["full_name"]] = item
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        print(f"error: search failed: {e}", file=sys.stderr)
        return 1

    repos = sorted((entry(i, token) for i in items.values()),
                   key=lambda r: r["full_name"].lower())
    write_atomic(args.out, {
        "topics": topics,
        "generated_at": datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0).isoformat(),
        "count": len(repos),
        "repositories": repos,
    })
    ok = [r for r in repos if r["status"] == "ok"]
    apps = sum(len(r["applications"]) for r in ok)
    print(f"{len(repos)} repositories, {len(ok)} released registries, "
          f"{apps} applications -> {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
