#include <fixture-a.h>

int fixture_b(void) { return fixture_a() + OFFSET; }
