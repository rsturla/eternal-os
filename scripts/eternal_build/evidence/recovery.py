"""Recover missing locks only for the audited pre-history release.

Schema 1 receipts omit test roots and repository origins. These digests bind
the published manifest and the exact RPMs checked against the final #99 locks.
See docs/build-transactions.md for the audit and retirement conditions.
"""

from collections import defaultdict
from hashlib import sha256
from pathlib import Path
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor

from eternal_build.adapters.repository import baseline_rpm, primary, source_name
from eternal_build.domain.model import Locked, LockHistory, Package, Published
from eternal_build.evidence import provenance
from eternal_build.evidence.generation import canonical


MANIFEST = '7a8423407fd9dcb6562c8adc97af118fa73b4be78b72d4c25c8d3000d20c2f61'
INVENTORIES = {
    'x86_64': '7d72bcb5bc8da18680c82b4ba915e7c62030f360d8771aac9995e1515c3a0299',
    'aarch64': '8011d3a1bf4ae9f2f294c9434a691f418159d058c13809be630a0f957c480b8e',
}


def audited(manifest: Published) -> bool:
    return sha256(canonical(manifest)).hexdigest() == MANIFEST


def receipt_lock(receipt: dict | None, output: dict, arch: str,
                 owners: dict[tuple[str, str], str]) -> Locked | None:
    """Resolve historical inputs by source and binary, never by current version."""
    if (not isinstance(receipt, dict) or receipt.get('schema') != 1
            or receipt.get('roots_complete') is not True or receipt.get('output') != output['name']
            or receipt.get('arch') not in (arch, 'noarch') or not isinstance(receipt.get('inputs'), list)
            or not receipt['inputs']):
        return None
    _, version, release = output['evr']
    if receipt.get('source') != f"{output['source']}-{version}-{release}.src.rpm":
        return None
    result: dict[str, set[str]] = defaultdict(set)
    for item in receipt['inputs']:
        if (not isinstance(item, dict) or item.get('root') not in ('build', 'sysroot')
                or item.get('arch') not in (arch, 'noarch') or not isinstance(item.get('name'), str)
                or not isinstance(item.get('source'), str) or not item['source'].endswith('.src.rpm')
                or not re.fullmatch('sha512:[0-9a-f]{128}', str(item.get('checksum')))):
            return None
        provider = owners.get((source_name(item['source']), item['name']))
        if provider is None:
            return None
        result[provider].add(item['name'])
    return {provider: sorted(names) for provider, names in result.items()}


def witnesses(arch: str, catalog: dict[str, Package], inventory: list[dict],
              sizes: dict[str, int]) -> tuple[dict[str, dict], dict[tuple[str, str], str]]:
    """Bind every sibling RPM, its recipe owner and the smallest audited output."""
    sources: dict[str, str] = {}
    for name, recipe in catalog.items():
        for source in recipe['targets'][arch]['sources']:
            if source in sources:
                return {}, {}
            sources[source] = name
    chosen: dict[str, dict] = {}
    owners = {}
    for entry in inventory:
        source, binary = entry['source'], entry['name']
        if source not in sources or binary not in sizes:
            return {}, {}
        owner = sources[source]
        owners[source, binary] = owner
        current = chosen.get(owner)
        if current is None or (sizes[binary], binary) < (sizes[current['name']], current['name']):
            chosen[owner] = entry
    rows = sorted((sources[r['source']], r['name'], r['source'], r['evr'], r['checksum'],
                   chosen[sources[r['source']]] is r) for r in inventory)
    if sha256(canonical(rows)).hexdigest() != INVENTORIES.get(arch):
        return {}, {}
    return chosen, owners


def recover(manifest: Published, catalog: dict[str, Package], baseline: dict[str, list[dict]],
            directory: Path) -> LockHistory:
    if not audited(manifest):
        return {}
    result: LockHistory = {}
    with tempfile.TemporaryDirectory(prefix='eternal-history-') as tmp, ThreadPoolExecutor(8) as pool:
        for arch, inventory in baseline.items():
            sizes = {str(r.findtext('{*}name')): int(r.find('{*}size').attrib['package'])
                     for r in primary(directory / arch)}
            chosen, owners = witnesses(arch, catalog, inventory, sizes)

            def read(entry: dict) -> Locked | None:
                # Network, integrity and rpmx failures must stop planning.
                receipt = provenance.read(baseline_rpm(entry, Path(tmp)))
                return receipt_lock(receipt, entry, arch, owners)

            for name, lock in zip(chosen, pool.map(read, chosen.values()), strict=True):
                if lock is not None:
                    result.setdefault(name, {})[arch] = lock
    return result
