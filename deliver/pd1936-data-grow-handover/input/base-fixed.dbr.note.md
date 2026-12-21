# input/base-fixed.dbr — cx55 fixed base (same 128 MiB logical seed, fsck-clean xattr key)

sha256 `5a23c90e12f66de607883b4e899a4ce34b86f55b9952ed17ab5e21d7867e37a2`, 1,048,720 B,
DBRDISK1, logical 134,217,728 B, logical sha256
`71cdea7c158e207b5538a9ea304ef7ca94a19f59f72ecae93f2cc576c97a1cf7`.

`base.dbr` (logical `aca7cfeb…`) is rejected by macOS fsck before resize:

    error: extended attribute (id 252): invalid key length (31), given name_len (20)
    fsroot tree is invalid

The single xattr key in fs-tree leaf block 30013 (entry 6, obj id 252,
name `com.apple.fs.symlink`, name_len 20) had an extra NUL counted in its key
length (31 instead of 8+2+20=30).  `base-fixed.dbr` is the same seed with that
key length fixed (key bytes shifted left by one so the key area is contiguous,
following koffs -1, free space 313/1562, Fletcher64 recomputed).  Only block
30013 differs from the original 128 MiB seed; container UUID `564e4057-…`,
volume UUID `171d2590-…`, NXSB block_count 32758 and every other block are
unchanged.

Use this file as the input to `scripts/seed-data-grow.py` (e.g. replace
`input/base.dbr` with it, or change the input path in `grow.sh` / the workflow).
