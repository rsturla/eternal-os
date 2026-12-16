#include <libdnf5-cli/argument_parser.hpp>
#include <libdnf5/conf/option_string.hpp>

#include <cassert>

int main() {
  libdnf5::cli::ArgumentParser parser;
  auto *root = parser.add_new_command("probe");
  parser.set_root_command(root);
  const char *invalid[] = {"probe", "--missing"};
  try {
    parser.parse(2, invalid);
  } catch (const libdnf5::cli::ArgumentParserUnknownArgumentError &) {
    return 0;
  }
  return 1;
}
