"""Interactive release helper. Run through make_release.sh from the checkout."""

import argparse
import datetime
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def git(*args, **kwargs):
    return subprocess.check_output(["git", *args], text=True, **kwargs).strip()


def confirm(question):
    while True:
        answer = input(f"{question} [y/n] ").strip().lower()
        if answer in ("y", "yes", "n", "no"):
            return answer.startswith("y")


def step(number, title):
    print(f"\n[{number}/8] {title}", flush=True)


def version_key(version):
    # Build metadata cannot distinguish releases on crates.io.
    number = r"(0|[1-9][0-9]*)"
    match = re.fullmatch(r"\.".join([number] * 3) + r"(?:-([a-zA-Z0-9.-]+))?", version)
    require(match, f"Expected major.minor.patch with optional prerelease: {version}")
    major, minor, patch, pre = match.groups()
    core = tuple(map(int, (major, minor, patch)))
    require(max(core) < 2**64, "Version component too large.")
    identifiers = []
    for part in pre.split(".") if pre else []:
        require(part and not (part.isdigit() and part.startswith("0") and len(part) > 1),
                f"Invalid prerelease: {version}")
        identifiers.append((0, int(part)) if part.isdigit() else (1, part))
    return core, pre is None, identifiers


def choose(current, choice):
    (major, minor, patch), stable, _ = version_key(current)
    options = {
        "patch": f"{major}.{minor}.{patch + int(stable)}",
        "minor": f"{major}.{minor + 1}.0",
        "major": f"{major + 1}.0.0",
    }
    if not choice:
        for i, (name, value) in enumerate(options.items(), 1):
            print(f"  {i}) {name:6} {value}")
        choice = input("  4) custom\n  q) quit\nSelect: ").strip()
        if choice.lower() == "q":
            sys.exit(0)
        choice = dict(zip("123", options)).get(choice, choice)
        if choice == "4":
            choice = input("Version: ").strip()
    target = options.get(choice, choice)
    require(version_key(target) > version_key(current), "Version must increase.")
    return target


def manifest_version(cwd="."):
    data = subprocess.check_output(
        ["cargo", "metadata", "--locked", "--no-deps", "--format-version", "1"], cwd=cwd)
    package, = json.loads(data)["packages"]
    require(package["name"] == "sqlens", "Expected the sqlens crate.")
    return package["version"]


def check_tree(commit):
    require(git("branch", "--show-current") == "main", "Switch to main first.")
    require(git("rev-parse", "HEAD") == commit, "HEAD changed during release.")
    require(not git("status", "--porcelain"), "Commit or stash all changes first.")


def remote_main():
    return git("ls-remote", "--exit-code", "origin", "refs/heads/main").split()[0]


def check_tags(tag, commit, resume):
    ref = f"refs/tags/{tag}"
    local = git("tag", "--list", tag)
    remote = dict(line.split()[::-1] for line in
                  git("ls-remote", "origin", ref, ref + "^{}").splitlines())
    if local:
        require(resume and git("rev-parse", ref + "^{}") == commit,
                f"Conflicting local tag {tag}.")
    if remote:
        require(resume and remote.get(ref + "^{}", remote[ref]) == commit,
                f"Conflicting remote tag {tag}.")
    return bool(local), bool(remote)


def published(version, commit, resume):
    url = f"https://crates.io/api/v1/crates/sqlens/{version}"
    request = Request(url, headers={"User-Agent": "sqlens-release (github.com/torpedro/sqlens)"})
    try:
        with urlopen(request, timeout=30) as response:
            json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return False
        raise
    require(resume, f"sqlens {version} is already published.")
    # A matching version alone is not proof that we published this commit.
    archive = f"sqlens-{version}"
    with urlopen(f"https://static.crates.io/crates/sqlens/{archive}.crate", timeout=30) as response:
        with tarfile.open(fileobj=io.BytesIO(response.read()), mode="r:gz") as package:
            info = json.load(package.extractfile(f"{archive}/.cargo_vcs_info.json"))["git"]
    require(info["sha1"] == commit and not info.get("dirty"),
            "Published crate does not match the release commit.")
    return True


def notes(base):
    tags = git("tag", "--merged", base, "--list", "v[0-9]*").splitlines()
    previous = max(tags, key=lambda tag: version_key(tag[1:])) if tags else None
    span = f"{previous}..{base}" if previous else base
    return git("log", "--no-merges", "--format=- %s (%h)", span) or "Maintenance release."


def prepare(root, current, target, dry_run):
    manifest = root / "Cargo.toml"
    content, count = re.subn(
        rf'(?m)^version = "{re.escape(current)}"$', f'version = "{target}"',
        manifest.read_text(), count=1)
    require(count, "Could not locate package version.")
    manifest.write_text(content)
    changelog = root / "CHANGELOG.md"
    heading = "## Unreleased\n"
    if changelog.exists() and heading in changelog.read_text():
        if dry_run or confirm("Move Unreleased entries into this release?"):
            section = f"{heading}\n## {target} - {datetime.date.today()}\n"
            changelog.write_text(changelog.read_text().replace(heading, section, 1))
    run("cargo", "check", "--quiet", cwd=root)
    require(manifest_version(root) == target, "Version update failed.")


def verify(root, resume):
    step(3, "Formatting")
    run("cargo", "fmt", "--all", "--check", cwd=root)
    step(4, "Clippy")
    run("cargo", "clippy", "--locked", "--all-targets", "--", "-D", "warnings", cwd=root)
    step(5, "Tests")
    run("cargo", "test", "--locked", "--all-targets", cwd=root)
    step(6, "Package verification")
    # Only the disposable clone may contain an uncommitted version bump.
    run("cargo", "publish", "--dry-run", "--locked", "--registry", "crates-io",
        *([] if resume else ["--allow-dirty"]), cwd=root)


def main():
    parser = argparse.ArgumentParser(prog="./scripts/make_release.sh", description=__doc__)
    parser.add_argument("bump", nargs="?", help="patch, minor, major, or a version")
    parser.add_argument("--dry-run", action="store_true", help="verify in a temporary clone only")
    parser.add_argument("--resume", action="store_true", help="continue a release commit at HEAD")
    args = parser.parse_args()
    if args.resume and args.bump:
        parser.error("--resume takes no version")

    step(1, "Checking repository")
    commit = git("rev-parse", "HEAD")
    check_tree(commit)
    remote = remote_main()
    base = git("rev-parse", "HEAD^") if args.resume else commit
    require(remote in (base, commit), "Synchronize main with origin/main first.")
    require(git("rev-parse", "--is-shallow-repository") == "false", "Fetch full history first.")

    step(2, "Checking version")
    current = manifest_version()
    print(f"Current version: {current}")
    target = current if args.resume else choose(current, args.bump)
    tag = f"v{target}"
    title = f"sqlens {target}"
    files = {"Cargo.toml", "Cargo.lock", "CHANGELOG.md"}
    if args.resume:
        version_key(target)
        changed = set(git("diff", "--name-only", base, commit).splitlines())
        require(git("log", "-1", "--format=%s") == title and
                "Cargo.toml" in changed and changed <= files,
                f"Expected a release commit named '{title}' at HEAD.")
    local_tag, remote_tag = check_tags(tag, commit, args.resume)
    uploaded = published(target, commit, args.resume)
    require(uploaded or not (local_tag or remote_tag), "Tag exists without a published crate.")
    body = notes(base)
    print(f"\n{title} ({tag}, main)\n\n{body}", flush=True)

    with tempfile.TemporaryDirectory(prefix="sqlens-release-") as directory:
        root = Path(directory)
        run("git", "clone", "--quiet", "--no-local", "--single-branch", "--branch", "main",
            ".", directory)
        require(git("rev-parse", "HEAD", cwd=root) == commit, "Source changed during clone.")
        if not args.resume:
            prepare(root, current, target, args.dry_run)
        verify(root, args.resume)
        changes = set(git("diff", "HEAD", "--name-only", cwd=root).splitlines())
        require(changes <= files and (not changes if args.resume else "Cargo.toml" in changes),
                "Unexpected changes during verification.")
        if changes:
            run("git", "add", "--", *sorted(changes), cwd=root)
        verified_tree = git("write-tree", cwd=root)
        patch = subprocess.check_output(["git", "diff", "--cached", "--binary"], cwd=root)
        if patch:
            print(patch.decode())

    if args.dry_run:
        print("Dry run complete. No checkout changes, pushes, uploads or tags.")
        if not uploaded:
            print(f"Plan: push main if needed, publish {title}, then tag {tag}.")
        else:
            print(f"{title} already published. Remote tag present: {remote_tag}.")
        print("Optional final step: create a GitHub Release.")
        return

    step(7, "Release commit and crates.io")
    if not args.resume:
        if not confirm(f"Commit as '{title}'?"):
            return
        check_tree(commit)
        run("git", "apply", "--index", "-", input=patch)
        run("git", "commit", "--only", "-m", title, "--", *sorted(changes))
        commit = git("rev-parse", "HEAD")
    print("To continue after a stop: ./scripts/make_release.sh --resume", flush=True)
    check_tree(commit)
    require(git("rev-parse", "HEAD^{tree}") == verified_tree,
            "Commit differs from verified source. Inspect changes before resuming.")
    if remote_main() != commit:
        if not confirm("Push release commit to origin/main?"):
            return
        require(remote_main() == base, "Remote main changed; stopping.")
        run("git", "push", "--no-follow-tags", "origin", f"{commit}:refs/heads/main")
    require(remote_main() == commit, "Release commit is not on origin/main.")
    if not uploaded:
        if not confirm(f"Publish {title} to crates.io? This version cannot be replaced."):
            return
        check_tree(commit)
        require(remote_main() == commit, "Remote main changed; stopping.")
        check_tags(tag, commit, False)
        run("cargo", "publish", "--locked", "--registry", "crates-io")
    else:
        print("Published crate matches HEAD; skipping upload.")

    step(8, "Tag and GitHub Release")
    check_tree(commit)
    local_tag, remote_tag = check_tags(tag, commit, True)
    if not remote_tag:
        if not local_tag:
            if not confirm(f"Create annotated tag {tag}?"):
                return
            run("git", "tag", "-a", tag, commit, "-m", title)
        if not confirm(f"Push {tag} to origin?"):
            return
        run("git", "push", "--no-follow-tags", "origin", f"refs/tags/{tag}")
    print(f"Published {title}: https://crates.io/crates/sqlens/{target}\n"
          f"Source: {tag} at {commit[:12]}")
    if not shutil.which("gh"):
        print("GitHub Release skipped. Install and authenticate gh, then use --resume.")
    elif subprocess.run(["gh", "release", "view", tag], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL).returncode == 0:
        print("GitHub Release already exists.")
    elif confirm(f"Create GitHub Release {tag} with the notes above?"):
        run("gh", "release", "create", tag, "--verify-tag", "--title", title,
            "--notes-file", "-", *([] if "-" not in target else ["--prerelease"]),
            input=body, text=True)


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nStopped.")
    except (OSError, subprocess.CalledProcessError, ValueError, tarfile.TarError, KeyError) as exc:
        sys.exit(f"Release failed: {exc}")
