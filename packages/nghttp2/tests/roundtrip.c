#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#define CHECK(expr)                                                            \
  do {                                                                         \
    if (!(expr)) {                                                             \
      fprintf(stderr, "%s:%d: %s failed\n", __FILE__, __LINE__, #expr);        \
      return 1;                                                                \
    }                                                                          \
  } while (0)
#include <nghttp2/nghttp2.h>
int main(void) {
  nghttp2_hd_deflater *encoder = NULL;
  nghttp2_hd_inflater *decoder = NULL;
  CHECK(nghttp2_hd_deflate_new(&encoder, 4096) == 0);
  CHECK(nghttp2_hd_inflate_new(&decoder) == 0);
  nghttp2_nv headers[] = {
      {(uint8_t *)":method", (uint8_t *)"GET", 7, 3, NGHTTP2_NV_FLAG_NONE},
      {(uint8_t *)":path", (uint8_t *)"/test", 5, 5, NGHTTP2_NV_FLAG_NONE}};
  uint8_t buffer[1024];
  nghttp2_ssize size =
      nghttp2_hd_deflate_hd2(encoder, buffer, sizeof buffer, headers, 2);
  CHECK(size > 0);
  size_t offset = 0, count = 0, calls = 0;
  int flags = 0;
  do {
    CHECK(++calls <= (size_t)size + 3);
    nghttp2_nv nv;
    nghttp2_ssize n = nghttp2_hd_inflate_hd3(decoder, &nv, &flags, buffer + offset,
                                       size - offset, 1);
    CHECK(n >= 0);
    offset += n;
    if (flags & NGHTTP2_HD_INFLATE_EMIT) {
      CHECK(count < 2);
      CHECK(nv.namelen == headers[count].namelen &&
            nv.valuelen == headers[count].valuelen);
      CHECK(!memcmp(nv.name, headers[count].name, nv.namelen));
      CHECK(!memcmp(nv.value, headers[count].value, nv.valuelen));
      ++count;
    }
  } while (!(flags & NGHTTP2_HD_INFLATE_FINAL));
  CHECK(count == 2 && offset == (size_t)size);
  CHECK(nghttp2_hd_inflate_end_headers(decoder) == 0);
  nghttp2_hd_deflate_del(encoder);
  nghttp2_hd_inflate_del(decoder);
  return 0;
}
