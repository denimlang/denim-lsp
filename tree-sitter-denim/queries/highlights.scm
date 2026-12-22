; Helix uses the first pattern that matches a node, so specific ones come first.

(line_comment) @comment
(block_comment) @comment
(string) @string
(raw_string) @string
(char) @constant.character
(escape_sequence) @constant.character.escape
(integer) @constant.numeric.integer
(float) @constant.numeric.float
(boolean) @constant.builtin.boolean

((keyword) @keyword.function . (identifier) @function
  (#eq? @keyword.function "fn"))

((keyword) @keyword.control
  (#any-of? @keyword.control
    "if" "then" "else" "for" "in" "while" "switch" "case" "default" "or" "return"
    "break" "continue" "with" "defer"))
((keyword) @keyword.control.import (#eq? @keyword.control.import "use"))
(keyword) @keyword

((identifier) @type.builtin
  (#any-of? @type.builtin
    "int" "i8" "i16" "i32" "i64" "u8" "u16" "u32" "u64" "w8" "w16" "w32" "w64"
    "f32" "f64" "bool" "string" "void" "never" "c_char" "c_int" "c_uint"
    "c_long" "c_ulong" "c_size" "c_ssize" "ref" "weak"))
((identifier) @variable.builtin (#eq? @variable.builtin "self"))

((type_identifier) @constant.builtin
  (#any-of? @constant.builtin "None" "Some" "Ok" "Err"))
(type_identifier) @type

((identifier) @function . (parens))
((identifier) @function . (brackets) . (parens))

((delimiter) @_dot . (identifier) @variable.other.member
  (#eq? @_dot "."))
(identifier) @variable

(operator) @operator
(delimiter) @punctuation.delimiter
["(" ")" "[" "]" "{" "}"] @punctuation.bracket
(interpolation ["{" "}"] @punctuation.special)
