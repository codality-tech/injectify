#!/usr/bin/env python3
"""
Checks the documentation against the package, so that what a reader (or a coding agent) is told
to call exists. Local only: it reads files and contacts no org.

  py scripts/py/check_docs.py                     # this repository's docs
  py scripts/py/check_docs.py ../unify/README.md  # and other Markdown files that use the package

What it checks, in every Markdown file given (prose and code blocks alike):
- `inj.Name`, `inj.Name.Inner` and `inj.Name.member(` name a global type, a type inside it, or a
  global member of it, as listed in docs/documentation/package_api.apex (regenerate that first);
- `App.s.member(`, `Unify.s.member(` and `app.member(` on an application name a member of
  IApplication or an interface it extends;
- a relative link names a file that exists, and its #anchor a heading in that file;
- a package alias (`Injectify@0.4.0-1`) and a package version Id (`04t...`) are ones
  sfdx-project.json knows.

A line that names something on purpose that is not in the package (say, to warn that `inj.Work`
is not visible) ends with the comment <!-- not-api -->.

Exits 1 when it finds a problem, so it can run before a commit or in CI.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
API_FILE = ROOT / 'docs' / 'documentation' / 'package_api.apex'
DEFAULT_DOCS = [
    'README.md',
    'CLAUDE.md',
    'CONTRIBUTING.md',
    'llms.txt',
    'docs/documentation/*.md',
    'skills/*/SKILL.md',
]
NOT_API = '<!-- not-api -->'
ENUM_METHODS = {'valueof', 'values', 'name', 'ordinal'}  # every Apex enum has them

TYPE_RE = re.compile(r'^\s*(?:[a-z]+\s+)*(class|interface|enum)\s+(\w+)(.*)\{\s*$')
MEMBER_RE = re.compile(r'(\w+)\s*\(')
FIELD_RE = re.compile(r'(\w+)\s*(?:=.*)?;\s*$')


class ApiType:
    def __init__(self, name, kind, parent):
        self.name = name
        self.kind = kind
        self.parent = parent
        self.supertypes = []
        self.members = set()
        self.nested = {}


def read_api(path):
    """The global types of the package: nested types, members and supertypes, by name."""
    top = {}
    stack = []
    for line in path.read_text(encoding='utf-8').splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('//'):
            continue
        found = TYPE_RE.match(line)
        if found:
            kind, name, rest = found.groups()
            parent = stack[-1] if stack else None
            entity = ApiType(name, kind, parent)
            entity.supertypes = re.findall(r'\b(I?[A-Z]\w*)\b', re.sub(r'\b(extends|implements)\b', ' ', rest))
            (parent.nested if parent else top)[name.lower()] = entity
            stack.append(entity)
            continue
        if stripped == '}':
            if stack:
                stack.pop()
            continue
        if not stack:
            continue
        current = stack[-1]
        if current.kind == 'enum':
            for constant in re.findall(r'\w+', stripped):
                current.members.add(constant.lower())
            current.members.update(ENUM_METHODS)
            continue
        method = MEMBER_RE.search(stripped)
        if method:
            current.members.add(method.group(1).lower())
            continue
        field = FIELD_RE.search(stripped)
        if field:
            current.members.add(field.group(1).lower())
    return top


def find_type(top, name):
    return top.get(name.lower())


def has_member(top, entity, member, seen=None):
    """Whether the type, or a type it extends or implements, has the member."""
    seen = seen or set()
    if entity is None or entity.name in seen:
        return False
    seen.add(entity.name)
    if member.lower() in entity.members or member.lower() in entity.nested:
        return True
    for supertype in entity.supertypes:
        if has_member(top, find_type(top, supertype), member, seen):
            return True
    return False


INJ_RE = re.compile(r'\binj\.([A-Z]\w*)((?:\.\w+)*)(\s*\()?')
APP_RE = re.compile(r'\b(?:App\.s|Unify\.s|app)\.(\w+)\s*\(')
LINK_RE = re.compile(r'\[[^\]]*\]\(([^)\s]+)\)')
ALIAS_RE = re.compile(r'\b(Injectify|Unify)@(\d+\.\d+\.\d+-\d+)\b')
VERSION_ID_RE = re.compile(r'\b04t[A-Za-z0-9]{12}(?:[A-Za-z0-9]{3})?\b')
HEADING_RE = re.compile(r'^(#{1,6})\s+(.*?)\s*#*\s*$')
FENCE_RE = re.compile(r'^\s*(```|~~~)')


def check_inj(top, line):
    problems = []
    for found in INJ_RE.finditer(line):
        first, rest, call = found.group(1), found.group(2), found.group(3)
        entity = find_type(top, first)
        if entity is None:
            problems.append(f'inj.{first} is not a global type')
            continue
        parts = [p for p in rest.split('.') if p]
        shown = f'inj.{first}'
        for index, part in enumerate(parts):
            if part.lower() == 'class':
                break  # the type itself (inj.IQuery.class): class is a reserved word, never a member
            last = index == len(parts) - 1
            inner = entity.nested.get(part.lower())
            if inner is not None and not (last and call):
                entity = inner
                shown += '.' + part
                continue
            if not has_member(top, entity, part):
                problems.append(f'{shown} has no global member or type {part}')
            break  # past a member, the chain is about what it returns
    return problems


def check_app(top, line):
    application = find_type(top, 'IApplication')
    problems = []
    for found in APP_RE.finditer(line):
        member = found.group(1)
        if not has_member(top, application, member):
            problems.append(f'{found.group(0).rstrip("(").strip()} is not a member of IApplication or ICore')
    return problems


def slug(heading):
    """The anchor GitHub gives a heading."""
    text = heading.replace('`', '')
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)  # a link's text
    text = text.strip().lower()
    text = re.sub(r'[^\w\- ]', '', text)
    return text.replace(' ', '-')


def anchors_of(path, cache):
    if path not in cache:
        found = set()
        counts = {}
        in_fence = False
        for line in path.read_text(encoding='utf-8').splitlines():
            if FENCE_RE.match(line):
                in_fence = not in_fence
                continue
            heading = None if in_fence else HEADING_RE.match(line)
            if heading:
                base = slug(heading.group(2))
                n = counts.get(base, 0)
                counts[base] = n + 1
                found.add(base if n == 0 else f'{base}-{n}')
        cache[path] = found
    return cache[path]


def check_links(doc, line, cache):
    problems = []
    for found in LINK_RE.finditer(line):
        target = found.group(1)
        if re.match(r'^[a-z]+:', target) or target.startswith('<'):
            continue  # http:, mailto: and the like
        file_part, _, anchor = target.partition('#')
        path = (doc.parent / file_part).resolve() if file_part else doc
        if not path.exists():
            problems.append(f'link to {target}: no such file')
            continue
        if anchor and path.suffix == '.md' and anchor.lower() not in anchors_of(path, cache):
            problems.append(f'link to {target}: no heading with that anchor')
    return problems


def known_packages():
    aliases = {}
    for project in [ROOT / 'sfdx-project.json', ROOT.parent / 'unify' / 'sfdx-project.json']:
        if project.exists():
            aliases.update(json.loads(project.read_text(encoding='utf-8')).get('packageAliases', {}))
    return aliases


def check_packages(line, aliases):
    problems = []
    for found in ALIAS_RE.finditer(line):
        alias = f'{found.group(1)}@{found.group(2)}'
        if alias not in aliases:
            problems.append(f'{alias} is not a package alias in sfdx-project.json')
    ids = {value[:15] for value in aliases.values()}
    for found in VERSION_ID_RE.finditer(line):
        if found.group(0)[:15] not in ids:
            problems.append(f'{found.group(0)} is not a package version in sfdx-project.json')
    return problems


def docs_from(arguments):
    if arguments:
        return [Path(a).resolve() for a in arguments]
    found = []
    for pattern in DEFAULT_DOCS:
        found.extend(sorted(ROOT.glob(pattern)))
    return found


def main(arguments):
    if not API_FILE.exists():
        print(f'{API_FILE} is missing: run scripts/py/package_api.py')
        return 1
    top = read_api(API_FILE)
    aliases = known_packages()
    cache = {}
    count = 0
    for doc in docs_from(arguments):
        for number, line in enumerate(doc.read_text(encoding='utf-8').splitlines(), start=1):
            if NOT_API in line:
                continue
            problems = check_inj(top, line) + check_app(top, line) + check_links(doc, line, cache) + check_packages(line, aliases)
            for problem in problems:
                count += 1
                try:
                    shown = doc.relative_to(ROOT.parent)
                except ValueError:
                    shown = doc
                print(f'{shown}:{number}: {problem}')
    print(f'{count} problem(s)' if count else 'No problems found')
    return 1 if count else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
