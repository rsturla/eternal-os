"""Directional ELF compatibility using GNU readelf in the C locale."""

import re
from typing import TypedDict


class Object(TypedDict):
    target: list[str]
    soname: str
    needed: list[str]
    exports: dict[str, str]
    imports: list[str]
    dynamic: bool
    required: dict[str, str]
    weak: list[str]


def parse(report: str) -> Object | None:
    sonames = re.findall(r'\(SONAME\).*?\[([^\]]+)\]', report)
    counts = re.findall(r"Symbol table '.dynsym' contains (\d+) entries:", report)
    header = re.findall(r'^\s*(Class|Data|Machine|Flags|OS/ABI|Type):[ \t]*(.+)$', report, re.MULTILINE)
    if len(sonames) > 1 or len(counts) != 1 or len(header) != 6 or len(dict(header)) != 6:
        return None
    identity = dict(header)
    if sonames and (identity['Type'].split()[0] != 'DYN' or 'PIE' in report.partition("Symbol table")[0].split()):
        return None
    # Compare the loader ABI across libraries and executables. Executables
    # may legitimately have a different ELF type and OS ABI tag.
    target = [identity[k] for k in ('Class', 'Data', 'Machine', 'Flags', 'OS/ABI')]
    versions: dict[str, str] = {}
    library = ''
    for line in report.splitlines():
        owner = re.search(r'Version: \d+\s+File: (\S+)\s+Cnt:', line)
        if owner:
            library = owner[1]
        version = re.search(r'Name: \S+\s+Flags: .*?Version: (\d+)', line)
        if version and library:
            versions[version[1]] = library
    imports, exports = set(), {}
    weak, required = set(), {}
    dynamic = False
    rows = 0
    for line in report.split("Symbol table '.dynsym'", 1)[1].splitlines():
        if rows == int(counts[0]):
            break
        fields = line.split()
        if not fields or not re.fullmatch(r'\d+:', fields[0]):
            continue
        if fields[0] != f'{rows}:' or len(fields) < 7:
            return None
        rows += 1
        _, _, size, kind, binding, visibility, section, *names = fields
        if binding == 'LOCAL' or visibility in ('HIDDEN', 'INTERNAL'):
            continue
        if not names or len(names) > 2 or (len(names) == 2 and not re.fullmatch(r'\(\d+\)', names[1])):
            return None
        name = names[0]
        if section == 'UND':
            imports.add(name)
            if binding == 'WEAK':
                weak.add(name)
            elif len(names) == 2:
                index = names[1][1:-1]
                if index not in versions:
                    return None
                required[name] = versions[index]
            dynamic |= name.partition('@')[0] in ('dlopen', 'dlmopen', 'dlsym', 'dlvsym')
            continue
        # A default definition satisfies both unversioned and versioned imports.
        signature = ' '.join([kind, binding, visibility, '' if kind in ('FUNC', 'IFUNC') else size])
        for key in ([name.split('@@')[0], name.replace('@@', '@')] if '@@' in name else [name]):
            if key in exports:
                return None
            exports[key] = signature
    if not rows or rows != int(counts[0]):
        return None
    return Object(target=target, soname=next(iter(sonames), ''),
                  needed=re.findall(r'\(NEEDED\).*?\[([^\]]+)\]', report),
                  exports=exports, imports=sorted(imports), dynamic=dynamic, required=required, weak=sorted(weak))


def losses(old: Object, new: Object) -> set[str] | None:
    """None requires conservative handling. An empty set proves no export loss."""
    if (not old['soname'] or old['soname'] != new['soname'] or old['target'] != new['target']
            or old['needed'] != new['needed']):
        return None
    return {key for key, signature in old['exports'].items() if new['exports'].get(key) != signature}


def affected(old: Object, new: Object, consumers: dict[str, Object] | None) -> bool:
    lost = losses(old, new)
    if lost is None or (lost and not consumers):
        return True
    if not lost:
        return False
    assert consumers
    # Include weak references and possible indirect bindings. A copy relocation
    # may put a reference in the executable's defined symbol table.
    direct = False
    for obj in consumers.values():
        if obj['dynamic'] or lost.intersection(obj['imports']) or lost.intersection(obj['exports']):
            return True
        direct |= old['soname'] in obj['needed'] and old['target'][:4] == obj['target'][:4]
    return not direct
