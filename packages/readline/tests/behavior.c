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
#include <readline/history.h>
#include <readline/readline.h>

int main(int argc, char **argv) {
  CHECK(argc == 2);
  if (!strcmp(argv[1], "history-lookup")) {
    using_history();
    clear_history();
    add_history("first");
    add_history("second");
    CHECK(history_length == 2);
    HIST_ENTRY *entry = history_get(history_base);
    CHECK(entry && entry->line);
    CHECK(!strcmp(entry->line, "first"));
    return 0;
  }
  if (!strcmp(argv[1], "history-expand")) {
    using_history();
    clear_history();
    add_history("first");
    add_history("second");
    char *expanded = NULL;
    CHECK(history_expand("!!", &expanded) == 1);
    CHECK(!strcmp(expanded, "second"));
    free(expanded);
    return 0;
  }
  if (!strcmp(argv[1], "history-file")) {
    using_history();
    clear_history();
    add_history("first");
    add_history("second");
    CHECK(write_history("history.txt") == 0);
    clear_history();
    CHECK(read_history("history.txt") == 0 && history_length == 2);
    return 0;
  }
  if (!strcmp(argv[1], "replace-line")) {
    rl_initialize();
    rl_replace_line("hello", 0);
    CHECK(!strcmp(rl_line_buffer, "hello"));
    return 0;
  }
  return 2;
}
