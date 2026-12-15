#include <sepol/cil/cil.h>
#include <sepol/policydb.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(expr)                                                            \
  do {                                                                         \
    if (!(expr)) {                                                             \
      fprintf(stderr, "%s:%d: %s failed\n", __FILE__, __LINE__, #expr);        \
      return 1;                                                                \
    }                                                                          \
  } while (0)

int main(void) {
  cil_db_t *cil = NULL;
  cil_db_init(&cil);
  CHECK(cil);
  const char invalid[] = "(unknown-keyword fixture)";
  CHECK(cil_add_file(cil, "invalid.cil", invalid, sizeof invalid - 1) == 0);
  CHECK(cil_compile(cil) != 0);
  cil_db_destroy(&cil);
  return 0;
}
