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
#include <selinux/context.h>
#include <selinux/label.h>
#include <selinux/selinux.h>
int main(void) {
  FILE *f = fopen("file_contexts", "w");
  CHECK(f);
  CHECK(fputs("/test(/.*)? system_u:object_r:tmp_t:s0\n", f) >= 0);
  CHECK(fclose(f) == 0);
  struct selinux_opt options[] = {{SELABEL_OPT_PATH, "file_contexts"}};
  struct selabel_handle *h = selabel_open(SELABEL_CTX_FILE, options, 1);
  CHECK(h);
  char *label = NULL;
  CHECK(selabel_lookup_raw(h, &label, "/test/file", 0) == 0);
  CHECK(!strcmp(label, "system_u:object_r:tmp_t:s0"));
  freecon(label);
  selabel_close(h);
  return 0;
}
