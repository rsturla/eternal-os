import ctypes as C

lib = C.CDLL("libblkid.so.1")
lib.blkid_new_probe.restype = C.c_void_p
lib.blkid_free_probe.argtypes = [C.c_void_p]
lib.blkid_free_probe.restype = None
lib.blkid_encode_string.argtypes = [C.c_char_p, C.c_void_p, C.c_size_t]
p = lib.blkid_new_probe()
assert p
lib.blkid_free_probe(p)
out = C.create_string_buffer(64)
assert (
    lib.blkid_encode_string(b"with space", out, 64) == 0
    and out.value == b"with\\x20space"
)
