// Lexical grammar for Denim highlighting: tokens plus balanced brackets and
// strings. It does not parse statements or expressions, so new syntax built from
// existing tokens needs no change here.
module.exports = grammar({
  name: "denim",
  word: ($) => $.identifier,
  extras: ($) => [/\s/, $.line_comment, $.block_comment],
  rules: {
    source_file: ($) => repeat($._token),

    _token: ($) =>
      choice(
        $.keyword,
        $.boolean,
        $.identifier,
        $.type_identifier,
        $.float,
        $.integer,
        $.string,
        $.raw_string,
        $.char,
        $.operator,
        $.delimiter,
        $.block,
        $.parens,
        $.brackets,
      ),

    block: ($) => seq("{", repeat($._token), "}"),
    parens: ($) => seq("(", repeat($._token), ")"),
    brackets: ($) => seq("[", repeat($._token), "]"),

    keyword: (_) =>
      choice(
        "as", "break", "case", "concept", "const", "continue", "default", "defer",
        "distinct", "else", "enum", "extern", "fn", "for", "if", "in", "mut", "or",
        "own", "pub", "return", "struct", "switch", "test", "then", "type",
        "unsafe", "use", "while", "with",
      ),
    boolean: (_) => choice("true", "false"),

    identifier: (_) => /[a-z_][A-Za-z0-9_]*/,
    type_identifier: (_) => /[A-Z][A-Za-z0-9_]*/,

    integer: (_) =>
      token(choice(/0[xX][0-9A-Fa-f_]+/, /0[bB][01_]+/, /0[oO][0-7_]+/, /[0-9][0-9_]*/)),
    float: (_) =>
      token(
        choice(
          /[0-9][0-9_]*\.[0-9][0-9_]*([eE][+-]?[0-9_]+)?/,
          /[0-9][0-9_]*[eE][+-]?[0-9_]+/,
        ),
      ),

    string: ($) =>
      seq(
        '"',
        repeat(choice($.escape_sequence, $.interpolation, token.immediate(prec(1, /[^"\\{\n]+/)))),
        token.immediate('"'),
      ),
    interpolation: ($) =>
      seq(token.immediate("{"), repeat($._token), "}"),
    raw_string: (_) => /`[^`]*`/,
    escape_sequence: (_) =>
      token.immediate(/\\([nrt\\"0{}']|x[0-9A-Fa-f]{2}|u\{[0-9A-Fa-f]+\})/),
    char: (_) => /'([^'\\\n]|\\(x[0-9A-Fa-f]{2}|.))*'/,

    operator: (_) =>
      token(
        choice(
          "..=", "..", "=>", "->", ":=", "<<=", ">>=", "+=", "-=", "*=", "/=", "%=",
          "&=", "|=", "^=", "==", "!=", "<=", ">=", "&&", "||", "<<", ">>",
          "=", "<", ">", "!", "+", "-", "*", "/", "%", "&", "|", "^", "~", "?",
        ),
      ),
    delimiter: (_) => choice(".", ",", ":", ";"),

    line_comment: (_) => token(seq("//", /[^\n]*/)),
    block_comment: ($) =>
      seq(
        "/*",
        repeat(choice($.block_comment, token.immediate(prec(-1, /[^*\/]+|\*|\//)))),
        token.immediate("*/"),
      ),
  },
});
