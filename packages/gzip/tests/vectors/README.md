# Known compressed data

`payload.bin` contains a text header, all 256 byte values repeated four times,
and a binary trailer. `known.gz` is the checked-in encoded form. The installed
decoder must recover the exact bytes.

The original test payload was compressed with CPython 3.15.2 using
`gzip.compress(payload, mtime=0)`.
