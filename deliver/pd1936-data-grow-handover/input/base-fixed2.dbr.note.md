# input/base-fixed2.dbr — rev2 (cx56): xattr name_len 20 -> 21 (counts the terminating NUL)

sha256 `9bb92f9d0267d4740102d8d4561cc2e4595bcc07ee00833b272d788766af7ab7`, 1,048,720 B,
DBRDISK1, logical 134,217,728 B, logical sha256
`836317142ce25ccb5623e43ed6281613796de866bf7926cd45d4de0a31e61161`.

Attempt 1 (`base-fixed.dbr`, name_len 20 / klen 30) made macOS fsck say:

    error: extended attribute (id 252): invalid name (com.apple.fs.symlink), given name_len (20)

Apple APFS Reference (2020-06-22) j_xattr_key_t:
`name_len` = "The length of the extended attribute's name, including the final
null character (U+0000)." - the NUL is part of the name and name_len counts it.
apfsck (apfsprogs) read_xattr_key(): `strlen(name)+1 != name_len` -> "wrong name
length"; last key byte must be 0; `size == sizeof(header)+namelen`.

So rev2 starts again from the ORIGINAL 128 MiB seed and changes only the 2-byte
name_len at block 30013 entry 6 (key offset 8) from 20 (0x14) to 21 (0x15).
klen stays 31 = 8 + 2 + 21; the key ends with the NUL (`...symlink\0`); key
layout, koffs and free space are the original ones.  Fletcher64 recomputed
(0x5cfae0eb0af2bf53).  Only block 30013 differs from seed-data.img (5 bytes:
1 byte of name_len + 4 checksum bytes).  Original seed (aca7cfeb...) untouched.
