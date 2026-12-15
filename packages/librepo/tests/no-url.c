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
#include <librepo/librepo.h>
int main(void) {
  LrHandle *handle = lr_handle_init();
  CHECK(handle);
  GError *error = NULL;
  CHECK(lr_handle_setopt(handle, &error, LRO_REPOTYPE, LR_YUMREPO));
  LrResult *result = lr_result_init();
  CHECK(result);
  CHECK(!lr_handle_perform(handle, result, &error));
  CHECK(error != NULL);
  g_clear_error(&error);
  lr_result_free(result);
  lr_handle_free(handle);
  return 0;
}
