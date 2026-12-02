#!/usr/bin/env python3
"""Append the repository's pull request template to an open PR's body.

`faur pr` writes the PR body from the commits and takes no body option, so a
repository's `pull_request_template.md` (often a checklist) never reaches the
PR. This helper reads the template from the checkout, appends it to the PR
body between hidden markers, optionally ticks chosen checklist items, and
writes the body back through GitHub's REST API (`gh api`), avoiding
`gh pr edit`.

Rerunning is idempotent: an existing marked section is replaced, and any item
already ticked in it (by the agent or a human on GitHub) stays ticked.

Prints one JSON object on stdout; logs go to stderr. Exit 0 on success,
including when the repository has no template; exit 1 on any failure.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

LOGGER = logging.getLogger('pr-template')
BEGIN = '<!-- pr-template:begin -->'
END = '<!-- pr-template:end -->'
TEMPLATE_DIRS = ('.github', '', 'docs')
TEMPLATE_NAME = 'pull_request_template.md'
PR_URL = re.compile(r'^https://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)/?$')
CHECKBOX = re.compile(r'^(\s*[-*+] \[)([ xX])(\]\s+)(\S.*)$')
SECTION = re.compile(re.escape(BEGIN) + r'.*?' + re.escape(END), re.S)
GH_TIMEOUT = 60.0
MAX_TEMPLATE_BYTES = 64 * 1024


class TemplateError(Exception):
    """The template cannot be applied; the PR body is left unchanged."""


@dataclass(frozen=True)
class PullRequest:
    owner: str
    repo: str
    number: int

    @property
    def endpoint(self) -> str:
        return f'repos/{self.owner}/{self.repo}/pulls/{self.number}'


@dataclass
class Result:
    ok: bool
    pr: str
    template: str | None = None
    changed: bool = False
    dry_run: bool = False
    ticked: list[str] = field(default_factory=list)
    error: str | None = None


def parse_pr_url(url: str) -> PullRequest:
    match = PR_URL.match(url.strip())
    if not match:
        raise TemplateError(f'not a GitHub pull request URL: {url!r}')
    return PullRequest(match[1], match[2], int(match[3]))


def find_template(root: Path) -> Path | None:
    """Return the default PR template GitHub would use, if the checkout has one.

    GitHub looks in `.github/`, the root, then `docs/`, matching the file name
    case-insensitively. A `PULL_REQUEST_TEMPLATE/` directory of several
    templates has no default and is ignored.
    """
    for directory in TEMPLATE_DIRS:
        base = root / directory if directory else root
        if not base.is_dir():
            continue
        for candidate in sorted(base.iterdir()):
            if candidate.name.lower() == TEMPLATE_NAME and candidate.is_file():
                return candidate
    return None


def checkbox_label(line: str) -> tuple[str, bool] | None:
    """Return (normalized label, ticked) for a Markdown task-list line."""
    match = CHECKBOX.match(line)
    if not match:
        return None
    return ' '.join(match[4].split()).casefold(), match[2] != ' '


def ticked_labels(text: str) -> set[str]:
    labels: set[str] = set()
    for line in text.splitlines():
        parsed = checkbox_label(line)
        if parsed and parsed[1]:
            labels.add(parsed[0])
    return labels


def render_template(template: str, tick: list[str], keep: set[str]) -> tuple[str, list[str]]:
    """Tick the items matching each `tick` substring plus the labels in `keep`.

    Each `tick` substring must match exactly one checklist item, so a reworded
    template fails loudly instead of ticking the wrong box.
    """
    lines = template.strip('\n').splitlines()
    items = [(index, checkbox_label(line)) for index, line in enumerate(lines)]
    items = [(index, parsed) for index, parsed in items if parsed]
    chosen: set[int] = {index for index, (label, done) in items if done or label in keep}
    for needle in tick:
        folded = ' '.join(needle.split()).casefold()
        matches = [index for index, (label, _) in items if folded and folded in label]
        if len(matches) != 1:
            raise TemplateError(f'--tick {needle!r} matches {len(matches)} checklist items, expected exactly one')
        chosen.add(matches[0])
    ticked: list[str] = []
    for index in sorted(chosen):
        match = CHECKBOX.match(lines[index])
        assert match is not None
        lines[index] = f'{match[1]}x{match[3]}{match[4]}'
        ticked.append(match[4])
    return '\n'.join(lines), ticked


def compose_body(body: str, template: str, tick: list[str]) -> tuple[str, list[str]]:
    """Return the PR body with the template section appended or replaced."""
    body = (body or '').replace('\r\n', '\n')
    keep: set[str] = set()
    sections = SECTION.findall(body)
    for section in sections:
        keep |= ticked_labels(section)
    rest = SECTION.sub('', body).rstrip()
    wanted = {parsed[0] for line in template.splitlines() if (parsed := checkbox_label(line))}
    present = {parsed[0] for line in rest.splitlines() if (parsed := checkbox_label(line))}
    if not sections and wanted and wanted <= present:
        # Someone already pasted the checklist without markers: tick in place.
        rendered, ticked = render_template(rest, tick, set())
        return f'{rendered}\n', ticked
    rendered, ticked = render_template(template, tick, keep)
    section = f'{BEGIN}\n{rendered}\n{END}'
    return (f'{rest}\n\n{section}\n' if rest else f'{section}\n'), ticked


def gh_api(args: list[str], payload: dict[str, str] | None = None) -> dict:
    cmd = ['gh', 'api', *args]
    started = time.monotonic()
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', suffix='.json') as handle:
        if payload is not None:
            json.dump(payload, handle)
            handle.flush()
            cmd += ['--input', handle.name]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=GH_TIMEOUT, check=False)
        except FileNotFoundError as exc:
            raise TemplateError('gh is not installed') from exc
        except subprocess.TimeoutExpired as exc:
            raise TemplateError(f'gh api timed out after {GH_TIMEOUT:.0f}s') from exc
    LOGGER.info('gh api %s exited %d in %.2fs', ' '.join(args), proc.returncode, time.monotonic() - started)
    LOGGER.debug('gh api stdout: %s', proc.stdout)
    if proc.returncode != 0:
        raise TemplateError(f'gh api {" ".join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}')
    try:
        data = json.loads(proc.stdout or '{}')
    except json.JSONDecodeError as exc:
        raise TemplateError(f'gh api returned invalid JSON: {exc}') from exc
    if not isinstance(data, dict):
        raise TemplateError('gh api returned an unexpected payload')
    return data


def repository_root(start: Path) -> Path:
    try:
        proc = subprocess.run(['git', '-C', str(start), 'rev-parse', '--show-toplevel'],
                              capture_output=True, text=True, timeout=GH_TIMEOUT, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise TemplateError(f'cannot run git: {exc}') from exc
    if proc.returncode != 0:
        raise TemplateError(f'{start} is not inside a Git checkout: {proc.stderr.strip()}')
    return Path(proc.stdout.strip())


def read_template(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_TEMPLATE_BYTES:
            raise TemplateError(f'{path} is larger than {MAX_TEMPLATE_BYTES} bytes')
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError) as exc:
        raise TemplateError(f'cannot read {path}: {exc}') from exc
    if not text.strip():
        raise TemplateError(f'{path} is empty')
    return text


def run(url: str, repo_dir: Path, tick: list[str], dry_run: bool) -> Result:
    result = Result(ok=False, pr=url, dry_run=dry_run)
    pr = parse_pr_url(url)
    template_path = find_template(repository_root(repo_dir))
    if template_path is None:
        LOGGER.info('no pull request template in the checkout; nothing to append')
        if tick:
            raise TemplateError('--tick given but the repository has no pull request template')
        result.ok = True
        return result
    result.template = str(template_path)
    template = read_template(template_path)
    current = gh_api([pr.endpoint]).get('body') or ''
    body, result.ticked = compose_body(current, template, tick)
    result.changed = body.strip() != current.replace('\r\n', '\n').strip()
    if dry_run:
        print(body, file=sys.stderr)
    elif result.changed:
        gh_api(['-X', 'PATCH', pr.endpoint], {'body': body})
        LOGGER.info('appended %s to %s (%d items ticked)', template_path.name, url, len(result.ticked))
    else:
        LOGGER.info('PR body already carries the template; unchanged')
    result.ok = True
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('pr_url', help='the PR URL faur pr printed, https://github.com/<owner>/<repo>/pull/<n>')
    parser.add_argument('--repo-dir', type=Path, default=Path.cwd(),
                        help='checkout holding the PR branch (default: current directory)')
    parser.add_argument('--tick', action='append', default=[], metavar='TEXT',
                        help='tick the one checklist item whose text contains TEXT (repeatable)')
    parser.add_argument('--dry-run', action='store_true', help='print the new body to stderr; change nothing')
    parser.add_argument('-v', '--verbose', action='store_true', help='log debug output')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(levelname)s: %(message)s', stream=sys.stderr)
    try:
        result = run(args.pr_url, args.repo_dir, args.tick, args.dry_run)
    except TemplateError as exc:
        LOGGER.error('%s', exc)
        result = Result(ok=False, pr=args.pr_url, dry_run=args.dry_run, error=str(exc))
    print(json.dumps(asdict(result)))
    return 0 if result.ok else 1


if __name__ == '__main__':
    sys.exit(main())
