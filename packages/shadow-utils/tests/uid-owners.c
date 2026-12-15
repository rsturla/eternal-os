#include <stdio.h>
#include <assert.h>
#include <shadow/subid.h>

int main(void) {
  assert(subid_init("rpmx-test", stderr));
  uid_t *owners = NULL;
  assert(subid_get_uid_owners(200000, &owners) == 1);
  assert(owners[0] == 24567);
  subid_free(owners);
  owners = NULL;
  assert(subid_get_uid_owners(200100, &owners) == 0);
  subid_free(owners);
  return 0;
}
