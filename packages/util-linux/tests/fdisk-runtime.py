import ctypes as C

lib = C.CDLL("libfdisk.so.1")
lib.fdisk_new_context.restype = C.c_void_p
lib.fdisk_unref_context.argtypes = [C.c_void_p]
lib.fdisk_unref_context.restype = None
lib.fdisk_get_nlabels.argtypes = [C.c_void_p]
lib.fdisk_get_nlabels.restype = C.c_size_t
p = lib.fdisk_new_context()
assert p and lib.fdisk_get_nlabels(p) > 0
lib.fdisk_unref_context(p)
