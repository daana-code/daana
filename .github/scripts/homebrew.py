"""Deterministic Homebrew formula generation for the public Daana release."""
import base64
import hashlib
import re
import urllib.parse
from pathlib import Path


TAP_REPOSITORY = 'daana-code/homebrew-tap'
RELEASE_REPOSITORY = 'daana-code/daana'
FORMULA_PATH = 'Formula/daana.rb'
PLATFORMS = ('darwin_arm64', 'linux_amd64', 'linux_arm64')
CHECKSUM_FILES = ('checksums.txt', 'checksums_darwin.txt')
CHECKSUM_LINE = re.compile(r'([0-9a-f]{64})  (\S+)')
VERSION = r'[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?'
ARCHIVE = re.compile(rf'(?:daana-cli|daana)_({VERSION})_(darwin_arm64|linux_amd64|linux_arm64)\.tar\.gz')
SHA1 = re.compile(r'[0-9a-f]{40}')


class FormulaError(Exception):
    """The supplied release assets cannot produce a supported formula."""


class TapUnavailable(FormulaError):
    """The public tap repository could not be resolved."""


def parse_checksums(assets):
    """Return the archive-to-digest map after checking both checksum files."""
    checksums = {}
    for checksum_file in CHECKSUM_FILES:
        data = assets.get(checksum_file)
        if data is None:
            raise FormulaError(f'missing {checksum_file}')
        try:
            lines = data.decode('utf-8').splitlines()
        except UnicodeDecodeError as error:
            raise FormulaError(f'invalid {checksum_file}') from error
        for line in lines:
            match = CHECKSUM_LINE.fullmatch(line)
            if not match or match.group(2) in checksums:
                raise FormulaError('checksum files are not canonical')
            checksums[match.group(2)] = match.group(1)
    return checksums


def supported_archives(tag, names):
    """Bind the platform set to one build version, including final releases from RC bytes."""
    version = tag[1:]
    if not re.fullmatch('v' + VERSION, tag) or '-rehearsal.' in tag.lower():
        raise FormulaError('unsupported release tag')
    found = {}
    versions = set()
    for name in names:
        if name in CHECKSUM_FILES:
            continue
        match = ARCHIVE.fullmatch(name)
        if not match or match[2] in found:
            raise FormulaError('unexpected archive name or platform')
        versions.add(match[1])
        found[match[2]] = name
    if set(found) != set(PLATFORMS) or len(versions) != 1:
        raise FormulaError('incomplete platform set or mixed build versions')
    build = versions.pop()
    final_from_rc = '-' not in version and re.fullmatch(re.escape(version) + r'-rc\.[1-9][0-9]*', build)
    if build != version and not final_from_rc:
        raise FormulaError('archive version does not match the release')
    return found


def asset_url(tag, name):
    return f'https://github.com/{RELEASE_REPOSITORY}/releases/download/{tag}/{name}'


def formula_text(tag, assets, candidate=None):
    """Verify the exact archive set and render the same bytes for the same release."""
    checksums = parse_checksums(assets)
    archives = supported_archives(tag, assets)
    if candidate is not None and ARCHIVE.fullmatch(archives['darwin_arm64'])[1] != candidate[1:]:
        raise FormulaError('archive version does not match the verified candidate')
    if set(checksums) != set(archives.values()):
        raise FormulaError('release assets do not match the supported platform set')
    for name, digest in checksums.items():
        if hashlib.sha256(assets[name]).hexdigest() != digest:
            raise FormulaError('archive checksum mismatch')
    return render_formula(tag, archives, checksums)


def render_formula(tag, archives, checksums):
    """Format archive names and digests already verified by the caller."""
    version = tag[1:]
    urls = {platform: asset_url(tag, name) for platform, name in archives.items()}
    # D10 final releases retain the RC binary and its version output.
    build_version = ARCHIVE.fullmatch(archives['darwin_arm64'])[1]
    tested_version = 'version.to_s' if build_version == version else f'"{build_version}"'
    return f'''class Daana < Formula
  desc "Command-line interface for the Daana platform"
  homepage "https://daana.dev"
  url "{urls['darwin_arm64']}"
  version "{version}"
  sha256 "{checksums[archives['darwin_arm64']]}"
  license :cannot_represent

  on_macos do
    depends_on arch: :arm64
  end

  on_linux do
    on_arm do
      url "{urls['linux_arm64']}"
      sha256 "{checksums[archives['linux_arm64']]}"
    end

    on_intel do
      url "{urls['linux_amd64']}"
      sha256 "{checksums[archives['linux_amd64']]}"
    end
  end

  def install
    bin.install "daana"
  end

  test do
    assert_match {tested_version}, shell_output("#{{bin}}/daana --version")
  end
end
'''


def release_asset_bytes(github, release, tag):
    """Download the five public assets named by a confirmed release response."""
    if not isinstance(release, dict) or release.get('tag_name') != tag or release.get('draft') is not False:
        raise FormulaError('release is not a public release of the requested tag')
    records = release.get('assets')
    if not isinstance(records, list) or len(records) != 5:
        raise FormulaError('release does not have exactly five assets')
    by_name = {}
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get('name'), str) or item['name'] in by_name:
            raise FormulaError('release asset response is incomplete')
        by_name[item['name']] = item
    supported_archives(tag, by_name)
    if not set(CHECKSUM_FILES) <= by_name.keys():
        raise FormulaError('release is missing a checksum file')
    assets = {}
    for name, item in by_name.items():
        url = asset_url(tag, name)
        if item.get('browser_download_url') != url or type(item.get('size')) is not int or item['size'] <= 0:
            raise FormulaError('unexpected public asset URL or size')
        data = github.request('GET', url, raw=True)
        if data is None or len(data) != item['size']:
            raise FormulaError('public asset size mismatch')
        assets[name] = data
    return assets


def write_formula(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def tap_commit(github, formula, tag):
    """Write one formula and confirm the exact Git blob, including on a retry."""
    repository = github.request('GET', '')
    if (not isinstance(repository, dict) or repository.get('full_name') != TAP_REPOSITORY
            or repository.get('private') is not False or not repository.get('default_branch')):
        raise TapUnavailable('tap repository is missing, inaccessible or not public')
    branch = repository['default_branch']
    path = f'/contents/{FORMULA_PATH}'
    read_path = f'{path}?ref={urllib.parse.quote(branch, safe="")}'
    current = github.request('GET', read_path)
    data = formula.encode('utf-8')
    digest = hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()
    payload = {'message': f'Update Daana to {tag}', 'content': base64.b64encode(data).decode('ascii'), 'branch': branch}
    if current is not None:
        if not isinstance(current, dict) or not SHA1.fullmatch(str(current.get('sha'))):
            raise FormulaError('unexpected tap file response')
        if current['sha'] == digest:
            return digest
        payload['sha'] = current['sha']
    github.request('PUT', path, payload=payload)
    observed = github.request('GET', read_path)
    if not isinstance(observed, dict) or observed.get('sha') != digest:
        raise FormulaError('tap formula write not confirmed')
    return digest
