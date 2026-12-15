use strict;
use warnings;
use Test::More;
my @numbers = sort {$a <=> $b} (4, 1, 3, 2);
is_deeply(\@numbers, [1, 2, 3, 4], 'numeric sorting');
done_testing;
