"""Deterministic Homebrew formula generation for the public Daana release."""
import base64
import hashlib
import io
import re
import struct
import tarfile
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
# Homebrew scans a numeric GitHub release tag first. For prerelease tags it
# recognizes these archive-name suffixes losslessly (at most two digits).
VERSION_FROM_URL = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+(?:-(?i:alpha|beta|pre|rc)(?:\.?[0-9]{1,2})?)?')
ELF_HEADER = struct.Struct('<16sHHIQQQIHHHHHH')
ELF_SECTION = struct.Struct('<IIQQQQIIQQ')
ELF_PROGRAM = struct.Struct('<IIQQQQQQ')
ELF_DYNAMIC = struct.Struct('<qQ')
VERNEED = struct.Struct('<HHIII')
VERNAUX = struct.Struct('<IHHII')
GLIBC_VERSION = re.compile(rb'GLIBC_([0-9]+(?:\.[0-9]+)+)')

GLIBC_REQUIREMENT = '''  class GlibcRequirement < Requirement
    MINIMUM_VERSION = "{floor}".freeze

    fatal true

    satisfy(build_env: false) do
      found = OS::Linux::Glibc.system_version
      !found.null? && found >= Version.new(MINIMUM_VERSION)
    end

    def message
      found = OS::Linux::Glibc.system_version
      detected = found.null? ? "System glibc not detected." : "System glibc #{{found}} found."
      "#{{detected}} Daana requires system glibc #{{MINIMUM_VERSION}} or newer on Linux AMD64."
    end
  end

'''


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


def archive_binary(data):
    """Read the canonical executable from a verified archive without extracting files."""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            members = [member for member in archive if member.name == 'daana']
            if len(members) != 1 or not members[0].isreg():
                raise FormulaError('archive must contain one regular daana executable')
            with archive.extractfile(members[0]) as stream:
                return stream.read()
    except (tarfile.TarError, EOFError, OSError) as error:
        raise FormulaError('unreadable release archive') from error


def elf_bytes(data, offset, size):
    if offset > len(data) or size > len(data) - offset:
        raise FormulaError('truncated ELF metadata')
    return data[offset:offset + size]


def elf_table(data, offset, size, count, layout):
    if count == 0 and offset == 0:
        return []
    if offset < ELF_HEADER.size or size != layout.size or not count:
        raise FormulaError('unsupported ELF table')
    return list(layout.iter_unpack(elf_bytes(data, offset, size * count)))


def elf_string(table, offset):
    end = table.find(b'\0', offset)
    if end <= offset:
        raise FormulaError('invalid ELF version-needs string')
    return table[offset:end]


def version_records(data, layout, start, count):
    """Follow the forward-only records in one GNU version-needs chain."""
    if not 0 < count <= len(data) // layout.size:
        raise FormulaError('invalid ELF version-needs count')
    for index in range(count):
        record = layout.unpack(elf_bytes(data, start, layout.size))
        following = record[-1]
        last = index + 1 == count
        if (last and following != 0) or (not last and following < layout.size):
            raise FormulaError('invalid ELF version-needs chain')
        yield start, record
        start += following


def elf_glibc_floor(binary, expected_machine):
    """Greatest numeric GLIBC need in a little-endian Linux ELF64 executable."""
    (ident, kind, machine, version, _, phoff, shoff, _, ehsize, phsize, phnum,
     shsize, shnum, _) = ELF_HEADER.unpack(elf_bytes(binary, 0, ELF_HEADER.size))
    if (ident[:7] != b'\x7fELF\x02\x01\x01' or kind not in (2, 3) or machine != expected_machine
            or version != 1 or ehsize != ELF_HEADER.size):
        raise FormulaError('unsupported Linux executable ELF header')
    sections = elf_table(binary, shoff, shsize, shnum, ELF_SECTION)
    needs = [section for section in sections if section[1] == 0x6ffffffe]  # SHT_GNU_verneed
    if not needs:
        # A stripped section table must not turn a dynamic version need into
        # an apparent static build. Look for the loader's version-need tags.
        for kind, _, offset, _, _, size, _, _ in elf_table(binary, phoff, phsize, phnum, ELF_PROGRAM):
            if kind == 2:  # PT_DYNAMIC
                dynamic = elf_bytes(binary, offset, size)
                if len(dynamic) % ELF_DYNAMIC.size:
                    raise FormulaError('invalid ELF dynamic segment')
                for tag, _ in ELF_DYNAMIC.iter_unpack(dynamic):
                    if tag == 0:  # DT_NULL
                        break
                    if tag in (0x6ffffffe, 0x6fffffff):  # DT_VERNEED, DT_VERNEEDNUM
                        raise FormulaError('ELF version-needs section is missing')
                else:
                    raise FormulaError('unterminated ELF dynamic segment')
        return None
    if len(needs) != 1:
        raise FormulaError('ambiguous ELF version-needs sections')
    _, _, _, _, offset, size, link, count, _, _ = needs[0]
    if not 0 < link < len(sections) or sections[link][1] != 3:  # SHT_STRTAB
        raise FormulaError('invalid ELF version-needs string table')
    strings = elf_bytes(binary, sections[link][4], sections[link][5])
    data = elf_bytes(binary, offset, size)
    versions = []
    for start, (version, aux_count, library, aux, following) in version_records(data, VERNEED, 0, count):
        if version != 1 or aux < VERNEED.size:
            raise FormulaError('invalid ELF version-needs record')
        elf_string(strings, library)
        entry = data[start:start + following] if following else data[start:]
        for _, (_, _, _, name, _) in version_records(entry, VERNAUX, aux, aux_count):
            match = GLIBC_VERSION.fullmatch(elf_string(strings, name))
            if match:
                versions.append(tuple(int(part) for part in match[1].split(b'.')))
    return '.'.join(map(str, max(versions))) if versions else None


def formula_text(tag, assets, candidate=None):
    """Verify the archive set and return the formula and measured Linux AMD64 floor."""
    checksums = parse_checksums(assets)
    archives = supported_archives(tag, assets)
    if candidate is not None and ARCHIVE.fullmatch(archives['darwin_arm64'])[1] != candidate[1:]:
        raise FormulaError('archive version does not match the verified candidate')
    if set(checksums) != set(archives.values()):
        raise FormulaError('release assets do not match the supported platform set')
    for name, digest in checksums.items():
        if hashlib.sha256(assets[name]).hexdigest() != digest:
            raise FormulaError('archive checksum mismatch')
    binary = archive_binary(assets[archives['linux_amd64']])
    floor = elf_glibc_floor(binary, expected_machine=62)  # EM_X86_64
    return render_formula(tag, archives, checksums, floor), floor


def render_formula(tag, archives, checksums, floor):
    """Format archive names and digests already verified by the caller."""
    version = tag[1:]
    urls = {platform: asset_url(tag, name) for platform, name in archives.items()}
    # D10 final releases retain the RC binary and its version output.
    build_version = ARCHIVE.fullmatch(archives['darwin_arm64'])[1]
    tested_version = 'version.to_s' if build_version == version else f'"{build_version}"'
    version_line = '' if VERSION_FROM_URL.fullmatch(version) else f'  version "{version}"\n'
    requirement = GLIBC_REQUIREMENT.format(floor=floor) if floor is not None else ''
    dependency = '      depends_on GlibcRequirement\n' if floor is not None else ''
    return f'''class Daana < Formula
{requirement}  desc "Command-line interface for the Daana platform"
  homepage "https://daana.dev"
  url "{urls['darwin_arm64']}"
{version_line}  sha256 "{checksums[archives['darwin_arm64']]}"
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
{dependency}    end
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
