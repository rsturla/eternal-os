assert(_VERSION == 'Lua 5.4')
local values = {3, 1, 2}
table.sort(values)
assert(table.concat(values, ',') == '1,2,3')
