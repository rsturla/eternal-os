#include <stdio.h>
#include <assert.h>
#include <shadow/subid.h>

int main(void) {
  assert(subid_init("rpmx-test", stderr));
  struct subid_range *ranges = NULL;
  assert(subid_get_uid_ranges("24567", &ranges) == 2);
  int first = 0, second = 0;
  for (int i = 0; i < 2; i++) {
    first += ranges[i].start == 200000 && ranges[i].count == 100;
    second += ranges[i].start == 300000 && ranges[i].count == 200;
  }
  assert(first == 1 && second == 1);
  subid_free(ranges);
  return 0;
}
