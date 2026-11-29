# Homebrew test captures

On 29 November 2026, `rc6-release.json` was projected from
`GET /repos/daana-code/daana/releases/tags/v1.0.0-rc.6` to the fields used by
the downloader. The two checksum files are the public assets' original bytes.
`rc6-daana.rb` is the bootstrapping tap formula at
`90c3b82be6876acfe907687dd909818c407f9d1d`. The optional `DAANA_RC6_ASSETS`
test replays all five downloaded assets and compares exact formula bytes.

`tap-repository.json` projects the public tap's repository response. The
Contents API read was observed on the tap's README and exposes the blob as
`sha`. The test double calculates this field from the bytes written. The
publisher checks the blob on a separate read after PUT.
