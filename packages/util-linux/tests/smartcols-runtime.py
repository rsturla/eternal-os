import ctypes as C

lib = C.CDLL("libsmartcols.so.1")
lib.scols_new_table.restype = C.c_void_p
lib.scols_table_new_column.argtypes = [C.c_void_p, C.c_char_p, C.c_double, C.c_int]
lib.scols_table_new_column.restype = C.c_void_p
lib.scols_table_new_line.argtypes = [C.c_void_p, C.c_void_p]
lib.scols_table_new_line.restype = C.c_void_p
lib.scols_line_set_data.argtypes = [C.c_void_p, C.c_size_t, C.c_char_p]
lib.scols_table_get_nlines.argtypes = [C.c_void_p]
lib.scols_table_get_nlines.restype = C.c_size_t
lib.scols_unref_table.restype = None
lib.scols_unref_table.argtypes = [C.c_void_p]
p = lib.scols_new_table()
assert p and lib.scols_table_new_column(p, b"NAME", 0, 0)
a = lib.scols_table_new_line(p, None)
assert (
    a
    and lib.scols_line_set_data(a, 0, b"fixture") == 0
    and lib.scols_table_get_nlines(p) == 1
)
lib.scols_unref_table(p)
