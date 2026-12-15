int fixture_a(void) { return MAJOR; }

#ifdef ADD_EXPORT
int fixture_extra(void) { return 42; }
#endif
