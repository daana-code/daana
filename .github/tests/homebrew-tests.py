"""Homebrew generation and post-publish behavior, with no network writes."""
import base64
import gzip
import io
import json
import os
import re
import shutil
import struct
import tarfile
import unittest
from hashlib import sha1
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from test_publish import Case, ROOT, RUN, SCRIPT, bundle_files, load, publisher, sha

FIXTURES = ROOT / '.github/tests/fixtures/homebrew'
RC6 = 'v1.0.0-rc.6'
TAP = publisher.homebrew.TAP_REPOSITORY


def elf(machine, needs=None):
    """Minimal ELF64 metadata fixture with a linked version-needs string table."""
    ident = b'\x7fELF\x02\x01\x01' + bytes(9)
    header = struct.Struct('<16sHHIQQQIHHHHHH')
    section = struct.Struct('<IIQQQQIIQQ')
    if needs is None:
        return header.pack(ident, 2, machine, 1, 0, 0, 0, 0, header.size, 0, 0, 0, 0, 0) + b'GLIBC_99.99'
    strings = b'\0libc.so.6\0GLIBC_99.99\0'  # A decoy outside the actual needs entries.
    aux = []
    for index, name in enumerate(needs):
        aux.append(struct.pack('<IHHII', 0, 0, index + 2, len(strings), 16 if index + 1 < len(needs) else 0))
        strings += name.encode() + b'\0'
    version_needs = struct.pack('<HHIII', 1, len(aux), 1, 16, 0) + b''.join(aux)
    sections = header.size + len(strings) + len(version_needs)
    return (header.pack(ident, 2, machine, 1, 0, 0, sections, 0, header.size, 0, 0, section.size, 3, 0)
            + strings + version_needs + bytes(section.size)
            + section.pack(0, 3, 0, 0, header.size, len(strings), 0, 0, 1, 0)
            + section.pack(0, 0x6ffffffe, 0, 0, header.size + len(strings), len(version_needs), 1, 1, 4, 0))


def release_bundle(tag, candidate, prefix, amd64=None):
    """Build actual tiny tarballs containing just the current executable."""
    def replace(files, manifest):
        for name in list(files):
            if name.startswith('assets/'):
                del files[name]
        for sums, platforms in (('checksums.txt', ('linux_amd64', 'linux_arm64')),
                                ('checksums_darwin.txt', ('darwin_arm64',))):
            lines = []
            for platform in platforms:
                payload = {
                    'linux_amd64': amd64 if amd64 is not None else elf(62),
                    'linux_arm64': elf(183),
                    'darwin_arm64': f'{candidate} {platform}\n'.encode(),
                }[platform]
                archive = io.BytesIO()
                entry = tarfile.TarInfo('daana')
                entry.size, entry.mode = len(payload), 0o755
                with tarfile.open(fileobj=archive, mode='w') as tar:
                    tar.addfile(entry, io.BytesIO(payload))
                name = f'{prefix}_{candidate[1:]}_{platform}.tar.gz'
                data = gzip.compress(archive.getvalue(), mtime=0)
                files[f'assets/{name}'] = data
                lines.append(f'{sha(data)}  {name}\n')
            files[f'assets/{sums}'] = ''.join(lines).encode()
        manifest['files'] = [{'name': name, 'size': len(data), 'sha256': sha(data)}
                             for name, data in sorted(files.items())]
    return bundle_files(tag=tag, candidate=candidate, mutate=replace)


def assets_from(files):
    return {name[7:]: data for name, data in files.items() if name.startswith('assets/')}


class Tap:
    def __init__(self, fault=None):
        self.fault = fault
        self.blob = None
        self.writes = []

    def request(self, method, path, payload=None):
        if method == 'GET' and path == '':
            if self.fault == 'missing':
                return None  # GitHub.request's normalized GET 404
            return json.loads((FIXTURES / 'tap-repository.json').read_text())
        if method == 'GET' and path == '/contents/Formula/daana.rb?ref=main':
            return {'sha': self.blob} if self.blob else None
        if method == 'PUT' and path == '/contents/Formula/daana.rb':
            self.writes.append(payload)
            if self.fault == 'permission':
                raise publisher.ApiError(403)
            if self.fault != 'unconfirmed':
                data = base64.b64decode(payload['content'], validate=True)
                self.blob = sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()
            return None  # The response body is deliberately unused.
        raise AssertionError((method, path))


class HomebrewTests(Case):
    def formula(self, tag, mode='publish', commit=True, token='tap-test-token', bundle=True):
        args = ['homebrew', '--tag', tag, '--mode', mode, '--out', str(self.root / 'Formula/daana.rb')]
        if bundle:
            args += ['--bundle', str(self.root / 'bundle')]
        if commit:
            args += ['--receipt', str(self.root / 'receipt.json'), '--commit']
        return self.run_cmd(*args, env={'TAP_TOKEN': token})

    def fake_tap(self, tap):
        original = self.module.GitHub

        def github(api, repo, token, **kwargs):
            if repo == TAP:
                self.assertEqual(token, 'tap-test-token')
                return tap
            return original(api, repo, token, **kwargs)
        return patch.object(self.module, 'GitHub', github)

    def test_successive_releases_update_only_from_their_own_verified_manifest(self):
        tap = Tap()
        previous = None
        for tag, candidate, prefix, amd64, floor in [
                ('v1.2.3-rc.2', 'v1.2.3-rc.2', 'daana-cli', elf(62, ['GLIBC_2.100', 'GLIBC_2.9']), '2.100'),
                ('v2.0.0', 'v2.0.0-rc.4', 'daana', elf(62), None)]:
            with self.subTest(tag=tag), self.fake_tap(tap):
                files = release_bundle(tag, candidate, prefix, amd64)
                (self.root / 'receipt.json').unlink(missing_ok=True)
                status, _, err = self.publish(tag=tag, files=files)
                self.assertEqual(status, 0, err)
                status, _, err = self.formula(tag)
                self.assertEqual(status, 0, err)
                formula = (self.root / 'Formula/daana.rb').read_text()
                entries = json.loads(files['bundle-manifest.json'])['files']
                archives = {entry['name'][7:]: entry['sha256'] for entry in entries if entry['name'].endswith('.tar.gz')}
                self.assertNotRegex(formula, r'(?m)^  version "')
                self.assertEqual(set(re.findall(r'url "([^"]+)"', formula)),
                                 {f'https://github.com/daana-code/daana/releases/download/{tag}/{name}' for name in archives})
                self.assertEqual(set(re.findall(r'sha256 "([^"]+)"', formula)), set(archives.values()))
                self.assertEqual(re.findall(r'^    bin\.install (.+)$', formula, re.M), ['"daana"'])
                version_assertion = 'version.to_s' if tag == candidate else f'"{candidate[1:]}"'
                self.assertIn('assert_match ' + version_assertion, formula)
                self.assertIn('license :cannot_represent', formula)
                self.assertEqual(base64.b64decode(tap.writes[-1]['content']), formula.encode())
                self.assertEqual(tap.writes[-1].get('sha'), previous)
                self.assertEqual(self.receipt()['homebrew']['blob_sha'], tap.blob)
                self.assertEqual(self.receipt()['homebrew']['glibc_floor'], floor)
                if floor is None:
                    self.assertNotIn('GlibcRequirement', formula)
                else:
                    self.assertIn(f'MINIMUM_VERSION = "{floor}".freeze', formula)
                    self.assertIn('depends_on GlibcRequirement', formula)
                previous = tap.blob
                writes = len(tap.writes)
                self.assertEqual(self.formula(tag)[0], 0)
                self.assertEqual(len(tap.writes), writes, 'an exact retry does not create an extra commit')
                shutil.rmtree(self.root / 'bundle')

    def test_rehearse_and_unconfirmed_receipts_never_touch_the_tap(self):
        tag = 'v1.2.3-rc.2'
        status, _, err = self.publish(tag=tag, mode='rehearse')
        self.assertEqual(status, 0, err)
        with patch.object(self.module, 'GitHub') as client:
            self.assertCode(self.formula(tag, mode='rehearse'), 'HOMEBREW_REHEARSE')
            self.assertCode(self.formula(tag), 'HOMEBREW_NOT_PUBLISHED')
            client.assert_not_called()
        self.assertFalse((self.root / 'Formula/daana.rb').exists())

    def test_missing_tap_or_permission_fails_after_publish_and_names_retry(self):
        tag = 'v1.2.3-rc.2'
        status, _, err = self.publish(tag=tag, files=release_bundle(tag, tag, 'daana'))
        self.assertEqual(status, 0, err)
        before = list(self.fake.requests)
        for fault, token, code in (
                ('missing', 'tap-test-token', 'HOMEBREW_TAP_MISSING_OR_INACCESSIBLE'),
                ('permission', 'tap-test-token', 'HOMEBREW_TAP_PERMISSION'),
                ('unconfirmed', 'tap-test-token', 'HOMEBREW_TAP_WRITE_UNCONFIRMED'),
                (None, '', 'HOMEBREW_TAP_TOKEN_UNAVAILABLE')):
            with self.subTest(fault=fault), self.fake_tap(Tap(fault)):
                result = self.formula(tag, token=token)
                self.assertCode(result, code)
                self.assertIn(self.module.homebrew_manual(tag), result[2])
                self.assertEqual((self.receipt()['state'], self.receipt()['published']), ('published', True))
                self.assertEqual(self.receipt()['homebrew']['refused'], code)
                self.assertEqual(self.fake.requests, before)

    def test_a_bundle_with_changed_receipt_digests_cannot_touch_the_tap(self):
        tag = 'v1.2.3-rc.2'
        self.assertEqual(self.publish(tag=tag, files=release_bundle(tag, tag, 'daana'))[0], 0)
        receipt = self.receipt()
        receipt['assets'][0]['sha256'] = '0' * 64
        (self.root / 'receipt.json').write_text(json.dumps(receipt))
        with patch.object(self.module, 'GitHub') as client:
            self.assertCode(self.formula(tag), 'HOMEBREW_RECEIPT_ASSETS_MISMATCH')
            client.assert_not_called()

    def test_bundle_identity_and_receipt_repository_are_bound(self):
        tag = 'v1.2.3-rc.2'
        self.assertEqual(self.publish(tag=tag, files=release_bundle(tag, tag, 'daana'))[0], 0)
        receipt_path = self.root / 'receipt.json'
        original = self.receipt()
        with patch.object(self.module, 'GitHub') as client:
            for changes, code in [
                    ({'repository': TAP}, 'HOMEBREW_NOT_PUBLISHED'),
                    ({'prepare_run_id': str(RUN)}, 'HOMEBREW_NOT_PUBLISHED'),
                    ({'tag_commit': 'a' * 40}, 'HOMEBREW_BUNDLE_MISMATCH')]:
                with self.subTest(changes=changes):
                    receipt_path.write_text(json.dumps(dict(original, **changes)))
                    self.assertCode(self.formula(tag), code)
            client.assert_not_called()

    def test_public_lookup_requires_a_public_exact_tag_and_fixed_downloads(self):
        original = json.loads((FIXTURES / 'rc6-release.json').read_text())
        for changes in [
                {'draft': True}, {'tag_name': 'v1.0.0-rc.7'}, {'assets': original['assets'][:-1]},
                {'assets': original['assets'][:-1] + original['assets'][:1]},
                {'assets': [dict(original['assets'][0], browser_download_url='https://example.invalid'), *original['assets'][1:]]}]:
            with self.subTest(changes=changes), patch.object(self.module, 'GitHub') as client:
                client.return_value.request.return_value = dict(original, **changes)
                self.assertCode(self.formula(RC6, commit=False, bundle=False), 'HOMEBREW_PUBLIC_ASSETS_INVALID')
                client.return_value.request.assert_called_once_with('GET', f'/releases/tags/{RC6}')

    def test_bad_public_downloads_fail_before_output(self):
        release = json.loads((FIXTURES / 'rc6-release.json').read_text())
        with patch.object(self.module, 'GitHub') as client:
            client.return_value.request.side_effect = [release, b'wrong-size']
            self.assertCode(self.formula(RC6, commit=False, bundle=False), 'HOMEBREW_PUBLIC_ASSETS_INVALID')
        self.assertFalse((self.root / 'Formula/daana.rb').exists())

    def test_matching_sizes_do_not_replace_checksum_verification(self):
        tag = 'v1.2.3-rc.2'
        files = release_bundle(tag, tag, 'daana')
        assets = {name[7:]: data for name, data in files.items() if name.startswith('assets/')}
        archives = self.module.homebrew.supported_archives(tag, assets)
        name = archives['linux_arm64']
        assets[name] = bytes([assets[name][0] ^ 1]) + assets[name][1:]
        metadata = {'tag_name': tag, 'draft': False, 'assets': [
            {'name': name, 'size': len(data), 'browser_download_url': self.module.homebrew.asset_url(tag, name)}
            for name, data in assets.items()]}
        with patch.object(self.module, 'GitHub') as client:
            client.return_value.request.side_effect = [metadata, *assets.values()]
            self.assertCode(self.formula(tag, commit=False, bundle=False), 'HOMEBREW_FORMULA_INVALID')
        self.assertFalse((self.root / 'Formula/daana.rb').exists())

    def test_final_formula_must_use_the_candidates_exact_archive_build(self):
        tag = 'v2.0.0'
        files = release_bundle(tag, 'v2.0.0-rc.1', 'daana')
        assets = {name[7:]: data for name, data in files.items() if name.startswith('assets/')}
        with self.assertRaisesRegex(self.module.homebrew.FormulaError, 'verified candidate'):
            self.module.homebrew.formula_text(tag, assets, candidate='v2.0.0-rc.2')

    def test_formula_requires_the_exact_platform_and_checksum_sets(self):
        tag = 'v2.0.0'
        files = release_bundle(tag, tag, 'daana')
        assets = {name[7:]: data for name, data in files.items() if name.startswith('assets/')}
        archive = 'daana_2.0.0_linux_amd64.tar.gz'
        for change in [
                {archive: None}, {archive: None, 'daana_2.0.0_linux_386.tar.gz': b'x'},
                {archive: None, 'daana_1.0.0_linux_amd64.tar.gz': b'x'},
                {'checksums.txt': assets['checksums.txt'].splitlines()[0] + b'\n'},
                {'checksums.txt': assets['checksums.txt'] * 2}, {'checksums_darwin.txt': None}]:
            with self.subTest(paths=list(change)):
                candidate = {name: data for name, data in dict(assets, **change).items() if data is not None}
                with self.assertRaises(self.module.homebrew.FormulaError):
                    self.module.homebrew.formula_text(tag, candidate)

    def test_other_accepted_prereleases_generate_and_rehearsal_tags_refuse(self):
        tag = 'v2.0.0-beta.3'
        files = release_bundle(tag, tag, 'daana')
        assets = {name[7:]: data for name, data in files.items() if name.startswith('assets/')}
        rendered, _ = self.module.homebrew.formula_text(tag, assets)
        self.assertNotIn('version "2.0.0-beta.3"', rendered)
        self.assertIn('/releases/download/v2.0.0-beta.3/', rendered)
        with patch.object(self.module, 'GitHub') as client:
            self.assertCode(self.formula(tag + '-rehearsal.1', commit=False, bundle=False), 'INPUT_INVALID')
            client.assert_not_called()
        rehearsal = tag + '-rehearsal.1'
        archives = release_bundle(rehearsal, rehearsal, 'daana')
        assets = {name[7:]: data for name, data in archives.items() if name.startswith('assets/')}
        with self.assertRaisesRegex(self.module.homebrew.FormulaError, 'unsupported release tag'):
            self.module.homebrew.formula_text(rehearsal, assets)

    def test_formula_version_overrides_only_lossy_url_inference(self):
        for version, explicit in [('1.2.3-rc.6', False), ('1.2.3-rc.123', True), ('1.2.3-preview.4', True)]:
            with self.subTest(version=version):
                tag = 'v' + version
                rendered, _ = self.module.homebrew.formula_text(tag, assets_from(release_bundle(tag, tag, 'daana')))
                versions = re.findall(r'^  version "([^"]+)"$', rendered, re.M)
                self.assertEqual(versions, [version] if explicit else [])

    def test_glibc_floor_uses_numeric_version_needs_and_ignores_definitions_and_decoys(self):
        dynamic = elf(62, ['GLIBC_2.10', 'GLIBC_2.2.5', 'GLIBC_2.9', 'GLIBCXX_9.9.9', 'GLIBC_PRIVATE'])
        self.assertEqual(self.module.homebrew.elf_glibc_floor(dynamic, 62), '2.10')
        self.assertIsNone(self.module.homebrew.elf_glibc_floor(elf(183), 183))
        self.assertIsNone(self.module.homebrew.elf_glibc_floor(elf(62), 62))

    def test_elf_with_stripped_required_version_metadata_refuses(self):
        header = bytearray(elf(62)[:64])
        struct.pack_into('<Q', header, 32, 64)  # e_phoff
        struct.pack_into('<HH', header, 54, 56, 1)  # e_phentsize, e_phnum
        dynamic = struct.pack('<qQqQ', 0x6ffffffe, 1, 0, 0)  # DT_VERNEED, DT_NULL
        program = struct.pack('<IIQQQQQQ', 2, 0, 120, 0, 0, len(dynamic), len(dynamic), 8)
        with self.assertRaisesRegex(self.module.homebrew.FormulaError, 'section is missing'):
            self.module.homebrew.elf_glibc_floor(header + program + dynamic, 62)

    def test_bad_elf_keeps_the_release_public_and_never_writes_the_tap(self):
        tag = 'v1.2.3-rc.2'
        binary = elf(62, ['GLIBC_2.38'])[:-1]
        self.assertEqual(self.publish(tag=tag, files=release_bundle(tag, tag, 'daana', binary))[0], 0)
        with patch.object(self.module, 'GitHub') as client:
            result = self.formula(tag)
            self.assertCode(result, 'HOMEBREW_FORMULA_INVALID')
            self.assertIn(self.module.homebrew_manual(tag), result[2])
            client.assert_not_called()
        self.assertTrue(self.receipt()['published'])
        self.assertFalse((self.root / 'Formula/daana.rb').exists())

    def test_rc6_reference_uses_exact_published_urls_and_digests(self):
        release = json.loads((FIXTURES / 'rc6-release.json').read_text())
        sums = {name: (FIXTURES / f'rc6-{fixture}').read_bytes()
                for name, fixture in [('checksums.txt', 'checksums.txt'), ('checksums_darwin.txt', 'checksums-darwin.txt')]}
        archives = self.module.homebrew.supported_archives(RC6, [asset['name'] for asset in release['assets']])
        checksums = self.module.homebrew.parse_checksums(sums)
        rendered = self.module.homebrew.render_formula(RC6, archives, checksums, '2.38')
        self.assertEqual(rendered.encode(), (FIXTURES / 'rc6-daana.rb').read_bytes())
        self.assertEqual(set(re.findall(r'/releases/download/[^"]+', rendered)),
                         {asset['browser_download_url'].split('daana-code/daana')[1]
                          for asset in release['assets'] if asset['name'].endswith('.tar.gz')})

    @unittest.skipUnless(os.environ.get('DAANA_RC6_ASSETS'), 'set DAANA_RC6_ASSETS to the captured public downloads')
    def test_rc6_one_off_replays_captured_assets_and_matches_the_fast_lane(self):
        capture = Path(os.environ['DAANA_RC6_ASSETS'])
        release = json.loads((FIXTURES / 'rc6-release.json').read_text())
        by_url = {asset['browser_download_url']: asset['name'] for asset in release['assets']}

        def request(method, path, raw=False):
            self.assertEqual(method, 'GET')
            if path == f'/releases/tags/{RC6}':
                return release
            self.assertTrue(raw)
            return (capture / by_url[path]).read_bytes()

        with patch.object(self.module, 'GitHub') as client:
            client.return_value.request.side_effect = request
            status, _, err = self.formula(RC6, commit=False, bundle=False, token='unused')
            self.assertEqual(status, 0, err)
            client.assert_called_once_with(self.fake.base, 'daana-code/daana', '')
        self.assertEqual((self.root / 'Formula/daana.rb').read_bytes(), (FIXTURES / 'rc6-daana.rb').read_bytes())
        for asset in release['assets']:
            name = asset['name']
            for platform, machine, floor in [('linux_amd64', 62, '2.38'), ('linux_arm64', 183, None)]:
                if name.endswith(f'_{platform}.tar.gz'):
                    binary = self.module.homebrew.archive_binary((capture / name).read_bytes())
                    self.assertEqual(self.module.homebrew.elf_glibc_floor(binary, machine), floor, platform)


class HomebrewMutations(unittest.TestCase):
    def test_new_guards_bite(self):
        source = SCRIPT.read_text()
        for old, new, owner in [
            ("if args.mode != 'publish':", 'if False:', 'test_rehearse_and_unconfirmed_receipts_never_touch_the_tap'),
            ('if not homebrew_receipt_ok(receipt, args.tag):', 'if False:', 'test_rehearse_and_unconfirmed_receipts_never_touch_the_tap'),
            ('if receipt is not None and not homebrew_assets_match_receipt(assets, receipt):', 'if False:',
             'test_a_bundle_with_changed_receipt_digests_cannot_touch_the_tap'),
            ('if args.commit and not token:', 'if False:', 'test_missing_tap_or_permission_fails_after_publish_and_names_retry'),
            ('if not TAG.fullmatch(args.tag) or is_rehearsal(args.tag):', 'if not TAG.fullmatch(args.tag):',
             'test_other_accepted_prereleases_generate_and_rehearsal_tags_refuse'),
            ("and is_count(receipt.get('prepare_run_id')))", ')', 'test_bundle_identity_and_receipt_repository_are_bound'),
            ("docs_receipt_ok(receipt, tag) and receipt.get('repository') == homebrew.RELEASE_REPOSITORY",
             'docs_receipt_ok(receipt, tag)', 'test_bundle_identity_and_receipt_repository_are_bound'),
            ("if manifest['candidate_tag'] != receipt['candidate_tag'] or manifest['tag_commit'] != receipt['tag_commit']:",
             'if False:', 'test_bundle_identity_and_receipt_repository_are_bound'),
        ]:
            with self.subTest(guard=old):
                self.assertEqual(source.count(old), 1)
                mutant = type('Mutant', (HomebrewTests,), {'module': load(source.replace(old, new), name='homebrew_mutant')})
                result = unittest.TestResult()
                mutant(owner).run(result)
                self.assertFalse(result.wasSuccessful())

    def test_formula_and_tap_guards_bite(self):
        module_path = Path(publisher.homebrew.__spec__.origin)
        source = module_path.read_text()
        for old, new, owner in [
            ('if hashlib.sha256(assets[name]).hexdigest() != digest:', 'if False:',
             'test_matching_sizes_do_not_replace_checksum_verification'),
            ('if data is None or len(data) != item[\'size\']:', 'if False:',
             'test_bad_public_downloads_fail_before_output'),
            ("if candidate is not None and ARCHIVE.fullmatch(archives['darwin_arm64'])[1] != candidate[1:]:", 'if False:',
             'test_final_formula_must_use_the_candidates_exact_archive_build'),
            ("if not re.fullmatch('v' + VERSION, tag) or '-rehearsal.' in tag.lower():",
             "if not re.fullmatch('v' + VERSION, tag):", 'test_other_accepted_prereleases_generate_and_rehearsal_tags_refuse'),
            ("if not isinstance(release, dict) or release.get('tag_name') != tag or release.get('draft') is not False:",
             'if not isinstance(release, dict):', 'test_public_lookup_requires_a_public_exact_tag_and_fixed_downloads'),
            ("if item.get('browser_download_url') != url or type(item.get('size')) is not int or item['size'] <= 0:",
             "if type(item.get('size')) is not int:", 'test_public_lookup_requires_a_public_exact_tag_and_fixed_downloads'),
            ('if set(checksums) != set(archives.values()):', 'if False:', 'test_formula_requires_the_exact_platform_and_checksum_sets'),
            ("if not isinstance(observed, dict) or observed.get('sha') != digest:", 'if False:',
             'test_missing_tap_or_permission_fails_after_publish_and_names_retry'),
            ("if current['sha'] == digest:", 'if False:',
             'test_successive_releases_update_only_from_their_own_verified_manifest'),
            ('    bin.install "daana"', '    bin.install "daana", "daana-cli"',
             'test_successive_releases_update_only_from_their_own_verified_manifest'),
            ("'' if VERSION_FROM_URL.fullmatch(version) else", "'' if False else",
             'test_formula_version_overrides_only_lossy_url_inference'),
            ("'' if VERSION_FROM_URL.fullmatch(version) else", "'' if True else",
             'test_formula_version_overrides_only_lossy_url_inference'),
            ("map(str, max(versions))", "map(str, min(versions))",
             'test_glibc_floor_uses_numeric_version_needs_and_ignores_definitions_and_decoys'),
            ("        return None\n    if len(needs) != 1:", "        return '2.38'\n    if len(needs) != 1:",
             'test_glibc_floor_uses_numeric_version_needs_and_ignores_definitions_and_decoys'),
            ("GLIBC_REQUIREMENT.format(floor=floor) if floor is not None else ''",
             "GLIBC_REQUIREMENT.format(floor=floor)", 'test_successive_releases_update_only_from_their_own_verified_manifest'),
        ]:
            with self.subTest(guard=old):
                self.assertEqual(source.count(old), 1)
                mutated = ModuleType('formula_mutant')
                exec(compile(source.replace(old, new), str(module_path), 'exec'), mutated.__dict__)
                result = unittest.TestResult()
                with patch.object(publisher, 'homebrew', mutated):
                    HomebrewTests(owner).run(result)
                self.assertFalse(result.wasSuccessful())


if __name__ == '__main__':
    unittest.main()
