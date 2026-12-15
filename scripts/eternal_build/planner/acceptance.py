"""Explain which verified native tests had equivalent inputs after a full run."""

from dataclasses import dataclass

from eternal_build.evidence.acceptance import resolved_inputs


@dataclass(frozen=True)
class Inputs:
    binaries: dict
    sources: list
    definition: dict
    profile: str
    policy: str
    providers: list


def inputs(manifest: dict, record: dict) -> Inputs:
    arch = record['arch']
    return Inputs(record['binaries'], manifest['sources'], manifest['acceptance_plans'][arch],
                  manifest['test_profile'], manifest.get('acceptance_policy', ''),
                  resolved_inputs(record['acceptance_evidence']))


def compare(before: Inputs | None, after: Inputs) -> list[str]:
    """The solver has expanded cycles into concrete installed roots per architecture."""
    if not after.definition['cases']:
        return ['not-required']
    if not before:
        return ['new-target']
    changed = []
    if before.binaries != after.binaries:
        changed.append('binary')
    if before.sources != after.sources:
        changed.append('source')
    if before.definition != after.definition:
        changed.append('test')
    if before.profile != after.profile:
        changed.append('profile')
    if not after.policy or before.policy != after.policy:
        changed.append('execution-policy')
    if not after.providers or before.providers != after.providers:
        changed.append('installed-providers')
    return changed


def installed_test_edit(before: bytes, after: bytes) -> bool:
    """Recognize only recipe or output tests. Keep build.tests and all source inputs."""
    import yaml

    def split(raw):
        # Aliases can bind a test definition to a build step or vice versa.
        if any(isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken))
               for token in yaml.scan(raw)):
            raise ValueError('shared YAML nodes')
        recipe = yaml.compose(raw)
        if not isinstance(recipe, yaml.MappingNode):
            raise ValueError('invalid recipe')
        tests = []

        def extract(mapping):
            keys = [key.value for key, _ in mapping.value]
            if len(keys) != len(set(keys)):
                raise ValueError('duplicate recipe field')
            tests.append([yaml.serialize(value) for key, value in mapping.value if key.value == 'tests'])
            mapping.value = [(key, value) for key, value in mapping.value if key.value != 'tests']

        extract(recipe)
        for key, value in recipe.value:
            if key.value == 'outputs':
                if not isinstance(value, yaml.SequenceNode):
                    raise ValueError('invalid outputs')
                for output in value.value:
                    if not isinstance(output, yaml.MappingNode):
                        raise ValueError('invalid output')
                    extract(output)
        return yaml.serialize(recipe), tests

    try:
        old_build, old_tests = split(before)
        new_build, new_tests = split(after)
    except (ValueError, TypeError, yaml.YAMLError):
        return False
    return old_build == new_build and old_tests != new_tests
