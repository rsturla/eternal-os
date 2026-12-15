#include <stdio.h>
#include <assert.h>
#include <shadow/subid.h>

int main(void) {
  assert(subid_init("rpmx-test", stderr));
  struct subid_range *ranges = NULL;
  assert(subid_get_uid_ranges("24568", &ranges) == 0);
  subid_free(ranges);
  return 0;
}
