"""Production recipes and installed tests must resolve from Eternal alone."""

from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / 'profiles'


class ProductionProfiles(unittest.TestCase):
    def test_all_production_recipes_use_native_profile(self):
        for recipe in sorted((ROOT / 'packages').glob('*/package.yaml')):
            with self.subTest(recipe=recipe.parent.name):
                data = yaml.safe_load(recipe.read_text())
                path = (recipe.parent / data['build']['root']['profile']).resolve()
                if recipe.parent.name == 'gengetopt':
                    self.assertTrue(recipe.with_name('rhel-inputs.json').is_file())
                    self.assertEqual(path, recipe.with_name('rhel.profile.yaml'))
                    repos = yaml.safe_load(path.read_text())['repositories']
                    self.assertEqual(repos, [
                        {'id': f'rhel-{repo}', 'baseurl':
                         f'https://cdn-ubi.redhat.com/content/public/ubi/dist/ubi10/10/$basearch/{repo}/os'}
                        for repo in ('baseos', 'appstream')])
                else:
                    self.assertEqual(path, PROFILES / 'native.profile.yaml')

    def test_native_builds_include_local_network_names(self):
        profile = yaml.safe_load((PROFILES / 'native.profile.yaml').read_text())
        self.assertIn('eternal-baselayout', profile['packages']['install'])

    def test_only_eternal_supplies_build_and_acceptance_roots(self):
        for name in ('native', 'eternal'):
            with self.subTest(profile=name):
                profile = yaml.safe_load((PROFILES / f'{name}.profile.yaml').read_text())
                self.assertEqual(profile['releasever'], 'rolling')
                repository, = profile['repositories']
                self.assertEqual(repository['id'], 'eternal')
                self.assertEqual(repository['baseurl'], 'https://packages.eternal.sturla.tech/$releasever/$basearch')
                self.assertNotIn('metalink', repository)
                self.assertNotIn('mirrorlist', repository)
