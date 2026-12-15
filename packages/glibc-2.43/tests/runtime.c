#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <gnu/libc-version.h>
#include <locale.h>
#include <math.h>
#include <pthread.h>
#include <regex.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

static _Thread_local volatile int local;
static void *run(void *p) {
  (void)p;
  local = 42;
  assert(local == 42);
  return NULL;
}

static void check_threads(void) {
  pthread_t t;
  assert(pthread_create(&t, 0, run, 0) == 0);
  assert(pthread_join(t, 0) == 0);
  assert(local == 0);
  assert(pthread_equal(pthread_self(), pthread_self()));
}

static void check_strlcpy(void) {
  char b[8];
  assert(strlcpy(b, "abc", sizeof b) == 3 && !strcmp(b, "abc"));
}

static void check_calloc(void) {
  char *p = calloc(4096, 1);
  assert(p);
  for (int i = 0; i < 4096; i++)
    assert(!p[i]);
  free(p);
}

static void check_mapping(void) {
  char *p = mmap(0, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  assert(p != MAP_FAILED);
  strcpy(p, "mapped");
  assert(!strcmp(p, "mapped"));
  assert(!munmap(p, 4096));
}

static void check_regex(void) {
  regex_t re;
  assert(!regcomp(&re, "^a[0-9]+$", REG_EXTENDED));
  assert(!regexec(&re, "a123", 0, 0, 0));
  assert(regexec(&re, "b123", 0, 0, 0) == REG_NOMATCH);
  regfree(&re);
}

static void check_locale(void) {
  assert(setlocale(LC_ALL, "C.UTF-8"));
}

static void check_math(void) {
  volatile double x = 2.0;
  assert(fabs(log(exp(x)) - 2.0) < 1e-9);
}

static void check_errno(void) {
  errno = 0;
  assert(close(-1) == -1 && errno == EBADF);
}

int main(int argc, char **argv) {
  if (argc == 1) {
    puts(gnu_get_libc_version());
    return 0;
  }
  if (!strcmp(argv[1], "threads")) {
    check_threads();
    return 0;
  }
  if (!strcmp(argv[1], "strlcpy")) {
    check_strlcpy();
    return 0;
  }
  if (!strcmp(argv[1], "calloc")) {
    check_calloc();
    return 0;
  }
  if (!strcmp(argv[1], "mapping")) {
    check_mapping();
    return 0;
  }
  if (!strcmp(argv[1], "regex")) {
    check_regex();
    return 0;
  }
  if (!strcmp(argv[1], "locale")) {
    check_locale();
    return 0;
  }
  if (!strcmp(argv[1], "math")) {
    check_math();
    return 0;
  }
  if (!strcmp(argv[1], "errno")) {
    check_errno();
    return 0;
  }
  return 2;
}
