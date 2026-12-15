import ctypes as C

lib = C.CDLL("libmount.so.1")
lib.mnt_new_table.restype = C.c_void_p
lib.mnt_new_fs.restype = C.c_void_p
for n in ["mnt_unref_table", "mnt_unref_fs", "mnt_table_get_nents"]:
    getattr(lib, n).argtypes = [C.c_void_p]
lib.mnt_unref_fs.restype = None
lib.mnt_unref_table.restype = None
lib.mnt_fs_set_target.argtypes = [C.c_void_p, C.c_char_p]
lib.mnt_table_add_fs.argtypes = [C.c_void_p, C.c_void_p]
t = lib.mnt_new_table()
f = lib.mnt_new_fs()
assert t and f
assert (
    lib.mnt_fs_set_target(f, b"/fixture") == 0
    and lib.mnt_table_add_fs(t, f) == 0
    and lib.mnt_table_get_nents(t) == 1
)
lib.mnt_unref_fs(f)
lib.mnt_unref_table(t)
