import ctypes as C

lib = C.CDLL("libuuid.so.1")
a = C.create_string_buffer(16)
b = C.create_string_buffer(16)
text = C.create_string_buffer(37)
lib.uuid_generate.restype = None
lib.uuid_unparse.restype = None
lib.uuid_generate(a)
lib.uuid_unparse(a, text)
assert len(text.value) == 36
assert lib.uuid_parse(text, b) == 0 and lib.uuid_compare(a, b) == 0
assert lib.uuid_parse(b"invalid", b) != 0
