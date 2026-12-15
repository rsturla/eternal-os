#include <stdio.h>

extern int fixture_b(void);

int main(void) {
    printf("%d\n", fixture_b());
    return 0;
}
