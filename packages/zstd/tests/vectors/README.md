# Known compressed data

`payload.bin` contains a text header, all 256 byte values repeated four times,
and a binary trailer. `known.zst` is the checked-in encoded form. The installed
decoder must recover the exact bytes.

The original test payload was compressed with Zstandard CLI 1.5.7 using
`zstd -q --check -c`.
