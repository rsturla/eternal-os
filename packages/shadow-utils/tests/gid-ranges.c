#include <stdio.h>
#include <assert.h>
#include <shadow/subid.h>

int main(void) {
  assert(subid_init("rpmx-test", stderr));
  struct subid_range *ranges = NULL;
  assert(subid_get_gid_ranges("24567", &ranges) == 1);
  assert(ranges[0].start == 500000 && ranges[0].count == 50);
  subid_free(ranges);
  return 0;
}
