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
    executable: bool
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
    weak, strong, required = set(), set(), {}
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
            else:
                strong.add(name)
            if binding != 'WEAK' and len(names) == 2:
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
    executable = identity['Type'].startswith('EXEC') or bool(re.search(r'\(FLAGS_1\).*?\bPIE\b', report))
    return Object(target=target, executable=executable, soname=next(iter(sonames), ''),
                  needed=re.findall(r'\(NEEDED\).*?\[([^\]]+)\]', report),
                  exports=exports, imports=sorted(imports), dynamic=dynamic, required=required, weak=sorted(weak - strong))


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


def verify_objects(arch: str, objects: dict[str, Object]) -> None:
    """Check all release objects, including binaries outside the recipe catalog.

    Plugins can resolve unversioned imports in their host process. Only an
    executable supplies a closed starting point for that part of the check.
    """
    libraries: dict[tuple[tuple[str, ...], str], list[Object]] = {}
    for obj in objects.values():
        if obj['soname']:
            libraries.setdefault((tuple(obj['target'][:4]), obj['soname']), []).append(obj)
    for path, obj in objects.items():
        target = tuple(obj['target'][:4])
        todo = set(obj['needed'])
        seen: set[str] = set()
        missing = set(obj['imports']).difference(obj['weak']) if obj['executable'] else set()
        while todo:
            name = min(todo)
            todo.remove(name)
            seen.add(name)
            providers = libraries.get((target, name), [])
            if not providers:
                raise ValueError(f'{arch} {path} requires missing library {name}')
            for provider in providers:
                for symbol, owner in obj['required'].items():
                    if owner == name and symbol not in provider['exports']:
                        raise ValueError(f'{arch} {path} requires missing {symbol} from {name}')
            if missing:
                # Never union exports from alternative instances of a SONAME.
                missing = {symbol for symbol in missing
                           if not all(symbol in provider['exports'] for provider in providers)}
                common = set(providers[0]['needed'])
                for provider in providers[1:]:
                    common.intersection_update(provider['needed'])
                todo.update(common - seen)
        if missing:
            raise ValueError(f'{arch} {path} has unresolved imports: {sorted(missing)}')
